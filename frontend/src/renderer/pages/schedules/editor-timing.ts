/**
 * 引导式定时编辑器与 Atlas trigger 之间的无损投影。
 *
 * 对应 DSH `ui-schedule/src/client/editor-timing.ts`。DSH 的 `ScheduleTiming`
 * 是 RRULE/cron/at/every/daily/weekly 联合体；Atlas `/api/automations` 的
 * trigger 是 `{kind: cron|interval|date, cron_expr, tz, every_seconds, at}`。
 * 这里的 `triggerFromDraft` 就是 DSH `timingFromDraft` 的 Atlas 版本：
 *
 * - once      → date + at（按所选时区换算成带偏移的 ISO）
 * - minutely  → interval + every_seconds（N 分钟）
 * - hourly    → interval + every_seconds（N 小时）
 * - daily     → cron `分 时 * * *`
 * - weekly    → cron `分 时 * * 周`
 * - monthly   → cron `分 时 日 * *`
 * - advanced  → 原文 cron；无法被引导控件表达的原 trigger 走 retainedTrigger
 *
 * DSH 的 RRULE 文本、BYSECOND、BYSETPOS 等不在 MVP 范围内；读不到的形状会
 * 保留原 trigger（`retainedTrigger`），只要用户不改时间就不会重写规则。
 */

import { t } from '../../services/i18n';
import {
  cronDescription, cronFullRangeStep, nextCronOccurrence, parseCronExpression,
} from './cron.ts';
import type { ParsedCron } from './cron.ts';
import type { AtlasScheduleRecord, AtlasTrigger, FrequencyKind, SchedulableTriggerKind } from './task-record.ts';
import { taskLastRunAt, taskNextRunAt, triggerFrequencyKind } from './task-record.ts';
import {
  isoWeekday, systemTimeZone, wallTimeToInstant, zoneWallTime,
} from './time-zone.ts';

export type FrequencyPreset = FrequencyKind;

export interface TimingDraft {
  readonly frequency: FrequencyPreset;
  readonly interval: string;
  /** 所选时区里的墙钟起点，`YYYY-MM-DDTHH:MM:SS`。 */
  readonly start: string;
  readonly timeZone: string;
  /** advanced 模式下的五字段 cron 原文。 */
  readonly cron: string;
  /** ISO 周几（周一 1 … 周日 7）。 */
  readonly weekdays: readonly number[];
  /** 每月第几日；短月没有该日时由 cron 自然跳过。 */
  readonly monthDay: number;
  /** 每日/每周/每月使用的 `HH:MM`。 */
  readonly dailyTime: string;
  /** 无法被引导控件表达的原 trigger；advanced 且 cron 为空时原样保留。 */
  readonly retainedTrigger?: AtlasTrigger;
  /**
   * 原记录没有显式时区（后端按服务器本地时区解释）。为 true 且用户没有改过
   * 时区时，保存仍写空 tz，避免把“服务器本地时区”悄悄改成浏览器时区。
   */
  readonly timeZoneDefaulted?: boolean;
}

/** 提交给 `/api/automations` 的 trigger 投影。 */
export interface TriggerDraft {
  readonly kind: SchedulableTriggerKind;
  readonly cron_expr: string;
  readonly tz: string;
  readonly every_seconds: number;
  readonly at: string;
}

function twoDigits(value: number): string {
  return String(value).padStart(2, '0');
}

function formatWall(wall: { year: number; month: number; day: number; hour: number; minute: number }): string {
  return `${String(wall.year).padStart(4, '0')}-${twoDigits(wall.month)}-${twoDigits(wall.day)}T${twoDigits(wall.hour)}:${twoDigits(wall.minute)}:00`;
}

function fallbackWall(now: number): { year: number; month: number; day: number; hour: number; minute: number } {
  const date = new Date(now);
  return {
    year: date.getUTCFullYear(), month: date.getUTCMonth() + 1, day: date.getUTCDate(),
    hour: date.getUTCHours(), minute: date.getUTCMinutes(),
  };
}

/**
 * 新任务的默认时间：一小时后、本机时区、一次性。
 * @param now 参考时刻。
 */
export function defaultTiming(now = Date.now()): TimingDraft {
  const timeZone = systemTimeZone();
  const wall = zoneWallTime(now + 3_600_000, timeZone) ?? fallbackWall(now + 3_600_000);
  return {
    frequency: 'once',
    interval: '1',
    start: formatWall(wall),
    timeZone,
    cron: '',
    weekdays: [isoWeekday(wall.year, wall.month, wall.day)],
    monthDay: wall.day,
    dailyTime: `${twoDigits(wall.hour)}:${twoDigits(wall.minute)}`,
  };
}

const WALL_PATTERN = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?$/;

/** 解析编辑器里的墙钟文本；日期不存在时 undefined。 */
export function parseWallText(text: string): { year: number; month: number; day: number; hour: number; minute: number; second: number } | undefined {
  const match = WALL_PATTERN.exec(text.trim());
  if (match === null) return undefined;
  const [year, month, day, hour, minute, second] = [Number(match[1]), Number(match[2]), Number(match[3]), Number(match[4]), Number(match[5]), Number(match[6] ?? '0')];
  if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59 || second > 59) return undefined;
  const check = new Date(Date.UTC(year, month - 1, day));
  if (check.getUTCFullYear() !== year || check.getUTCMonth() + 1 !== month || check.getUTCDate() !== day) return undefined;
  return { year, month, day, hour, minute, second };
}

function clockParts(dailyTime: string): { hour: number; minute: number } {
  const match = /^([01]\d|2[0-3]):([0-5]\d)$/.exec(dailyTime);
  if (match === null) return { hour: 0, minute: 0 };
  return { hour: Number(match[1]), minute: Number(match[2]) };
}

/** 保存时是否写显式时区；原记录本来没有时区就继续留空。 */
function cronZone(draft: TimingDraft): string {
  return draft.timeZoneDefaulted === true ? '' : draft.timeZone;
}

/**
 * 引导值 → Atlas trigger。
 *
 * 与 DSH 一样，`advanced` 且文本为空时返回保留的 typed 规则，因此只改标题
 * 不会重写规则。`once` 的 `at` 带时区偏移，后端 `datetime.fromisoformat`
 * 可以直接消费。
 * @param draft 当前编辑器值。
 */
export function triggerFromDraft(draft: TimingDraft): TriggerDraft {
  if (draft.frequency === 'advanced') {
    const expression = draft.cron.trim();
    if (expression === '' && draft.retainedTrigger !== undefined) {
      const retained = draft.retainedTrigger;
      if (retained.kind === 'cron' || retained.kind === 'interval' || retained.kind === 'date') {
        return {
          kind: retained.kind,
          cron_expr: retained.cron_expr ?? '',
          tz: retained.tz ?? '',
          every_seconds: Number(retained.every_seconds ?? 0),
          at: retained.at ?? '',
        };
      }
    }
    return { kind: 'cron', cron_expr: expression, tz: cronZone(draft), every_seconds: 0, at: '' };
  }
  if (draft.frequency === 'once') {
    const wall = parseWallText(draft.start);
    const instant = wall === undefined ? undefined : wallTimeToInstant(wall, draft.timeZone);
    return {
      kind: 'date',
      cron_expr: '',
      tz: '',
      every_seconds: 0,
      at: instant === undefined ? '' : new Date(instant).toISOString(),
    };
  }
  if (draft.frequency === 'minutely' || draft.frequency === 'hourly') {
    const count = /^[1-9]\d*$/.test(draft.interval) ? Number(draft.interval) : 1;
    return {
      kind: 'interval',
      cron_expr: '',
      tz: '',
      every_seconds: count * (draft.frequency === 'hourly' ? 3_600 : 60),
      at: '',
    };
  }
  const { hour, minute } = clockParts(draft.dailyTime);
  let expression: string;
  if (draft.frequency === 'daily') {
    expression = `${minute} ${hour} * * *`;
  } else if (draft.frequency === 'weekly') {
    const days = draft.weekdays.length === 0
      ? [isoWeekdayFromWall(draft.start)]
      : [...draft.weekdays].sort((left, right) => left - right);
    expression = `${minute} ${hour} * * ${days.map((day) => day % 7).join(',')}`;
  } else {
    expression = `${minute} ${hour} ${draft.monthDay} * *`;
  }
  return { kind: 'cron', cron_expr: expression, tz: cronZone(draft), every_seconds: 0, at: '' };
}

function isoWeekdayFromWall(start: string): number {
  const wall = parseWallText(start);
  return wall === undefined ? 1 : isoWeekday(wall.year, wall.month, wall.day);
}

/** Atlas trigger 的语义相等判断；只比较决定触发时刻的字段。 */
export function sameTrigger(left: AtlasTrigger, right: AtlasTrigger): boolean {
  return left.kind === right.kind
    && (left.cron_expr ?? '') === (right.cron_expr ?? '')
    && (left.tz ?? '') === (right.tz ?? '')
    && Number(left.every_seconds ?? 0) === Number(right.every_seconds ?? 0)
    && (left.at ?? '') === (right.at ?? '');
}

/** 从 `at` 文本得到绝对时刻；后端把无偏移文本按 UTC 解释。 */
export function parseAtInstant(at: string): number | undefined {
  const text = at.trim();
  if (text === '') return undefined;
  const hasOffset = /[zZ]$|[+-]\d\d:?\d\d$/.test(text);
  const instant = Date.parse(hasOffset ? text : `${text}Z`);
  return Number.isFinite(instant) ? instant : undefined;
}

/**
 * 把一条已存记录恢复成编辑器值；无法引导表达的规则保留原文/原 trigger。
 * @param record 已存自动化记录。
 * @param now 当前时刻，用于锚定新的周期显示。
 */
export function timingFromRecord(record: AtlasScheduleRecord, now = Date.now()): TimingDraft {
  const initial = defaultTiming(now);
  const trigger = record.trigger;
  const anchorMs = parseAtInstant(taskNextRunAt(record))
    ?? parseAtInstant(taskLastRunAt(record))
    ?? now + 3_600_000;
  const frequency = triggerFrequencyKind(record);
  if (trigger.kind === 'date') {
    const instant = trigger.at === undefined ? undefined : parseAtInstant(trigger.at);
    if (instant === undefined) return { ...initial, frequency: 'once' };
    const raw = trigger.at ?? '';
    // 无偏移文本被后端按 UTC 解释；若改用本机时区显示，保存时会改变时刻。
    const naive = !/[zZ]$|[+-]\d\d:?\d\d$/.test(raw.trim());
    const timeZone = naive ? 'UTC' : systemTimeZone();
    const wall = zoneWallTime(instant, timeZone) ?? fallbackWall(instant);
    return { ...initial, frequency: 'once', start: formatWall(wall), timeZone };
  }
  if (trigger.kind === 'interval') {
    const timeZone = systemTimeZone();
    const wall = zoneWallTime(anchorMs, timeZone) ?? fallbackWall(anchorMs);
    const guided = {
      ...initial,
      start: formatWall(wall),
      timeZone,
      dailyTime: `${twoDigits(wall.hour)}:${twoDigits(wall.minute)}`,
      monthDay: wall.day,
      weekdays: [isoWeekday(wall.year, wall.month, wall.day)],
    };
    if (frequency === 'minutely' || frequency === 'hourly') {
      const seconds = Number(trigger.every_seconds ?? 0);
      return { ...guided, frequency, interval: String(seconds / (frequency === 'hourly' ? 3_600 : 60)) };
    }
    return { ...initial, frequency: 'advanced', timeZone, retainedTrigger: trigger };
  }
  if (trigger.kind === 'cron') {
    const expression = trigger.cron_expr ?? '';
    const storedZone = (trigger.tz ?? '').trim();
    const timeZone = storedZone || systemTimeZone();
    const timeZoneDefaulted = storedZone === '';
    const parsed = parseCronExpression(expression);
    if (frequency === 'advanced' || parsed === undefined) {
      return { ...initial, frequency: 'advanced', cron: expression, timeZone, timeZoneDefaulted };
    }
    const wall = zoneWallTime(anchorMs, timeZone) ?? fallbackWall(anchorMs);
    const guided = {
      ...initial,
      start: formatWall(wall),
      timeZone,
      timeZoneDefaulted,
      cron: expression,
      dailyTime: `${twoDigits(parsed.hours.values[0] ?? wall.hour)}:${twoDigits(parsed.minutes.values[0] ?? wall.minute)}`,
      monthDay: parsed.daysOfMonth.values[0] ?? wall.day,
      weekdays: parsed.daysOfWeek.values.map((day) => (day === 0 ? 7 : day)).sort((left, right) => left - right),
    };
    if (frequency === 'hourly') {
      const step = cronFullRangeStep(parsed.hours.values, 0, 23) ?? 1;
      return { ...guided, frequency, interval: String(step) };
    }
    if (frequency === 'minutely') {
      const step = cronFullRangeStep(parsed.minutes.values, 0, 59) ?? 1;
      return { ...guided, frequency, interval: String(step) };
    }
    return { ...guided, frequency };
  }
  return { ...initial, frequency: 'advanced', retainedTrigger: trigger };
}

/**
 * 校验时间字段；返回第一条中文修正提示，undefined 表示通过。
 * 名称/指令/目标由页面负责。
 */
export function timingIssue(draft: TimingDraft): string | undefined {
  if (draft.frequency === 'minutely' || draft.frequency === 'hourly') {
    if (!/^[1-9]\d*$/.test(draft.interval) || !Number.isSafeInteger(Number(draft.interval))) {
      return t("间隔必须是大于 0 的整数");
    }
  }
  if (draft.frequency === 'weekly' && draft.weekdays.length === 0) return t("每周至少选择一天");
  if (draft.frequency === 'monthly' && (!Number.isInteger(draft.monthDay) || draft.monthDay < 1 || draft.monthDay > 31)) {
    return t("每月日期必须在 1–31 之间");
  }
  if ((draft.frequency === 'daily' || draft.frequency === 'weekly' || draft.frequency === 'monthly')
    && !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(draft.dailyTime)) {
    return t("时间必须是 HH:MM");
  }
  if (draft.frequency === 'once') {
    const wall = parseWallText(draft.start);
    if (wall === undefined) return t("请选择有效的执行日期与时间");
    if (wallTimeToInstant(wall, draft.timeZone) === undefined) {
      return t("该墙钟时间在所选时区不存在（夏令时跳变），请换一个时间");
    }
  }
  if (draft.frequency === 'advanced') {
    if (draft.cron.trim() === '' && draft.retainedTrigger !== undefined) return undefined;
    if (parseCronExpression(draft.cron) === undefined) {
      return t("cron 表达式无效：需要 5 个字段（分 时 日 月 周）");
    }
  }
  return undefined;
}

/** 当前引导值的一句话描述，用于编辑器预览。 */
export function describeTimingDraft(draft: TimingDraft): string {
  if (draft.frequency === 'advanced') {
    const parsed = parseCronExpression(draft.cron);
    if (parsed !== undefined) return cronDescription(parsed);
    return draft.cron.trim() === '' && draft.retainedTrigger !== undefined
      ? '保留原有规则，不做改写'
      : '无效的 cron 表达式';
  }
  if (draft.frequency === 'minutely' || draft.frequency === 'hourly') {
    const count = /^[1-9]\d*$/.test(draft.interval) ? Number(draft.interval) : 1;
    return draft.frequency === 'hourly' ? `每 ${count} 小时` : `每 ${count} 分钟`;
  }
  const trigger = triggerFromDraft(draft);
  if (trigger.kind === 'date') {
    const instant = parseAtInstant(trigger.at);
    return instant === undefined ? '执行一次（时间无效）' : `执行一次：${formatDraftInstant(instant, draft.timeZone)}`;
  }
  const parsed = parseCronExpression(trigger.cron_expr);
  return parsed === undefined ? '无效的 cron 表达式' : cronDescription(parsed);
}

function formatDraftInstant(instant: number, timeZone: string): string {
  try {
    return new Intl.DateTimeFormat('zh-CN', {
      timeZone, year: 'numeric', month: 'short', day: 'numeric',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
    }).format(instant);
  } catch {
    return new Date(instant).toISOString();
  }
}

/**
 * 引导值接下来的若干次触发时刻；无法计算时返回空数组。
 * interval 没有持久锚点，这里以 `now` 为起点给出理论节奏，仅用于预览。
 */
export function nextTimingOccurrences(draft: TimingDraft, count = 3, now = Date.now()): number[] {
  const trigger = triggerFromDraft(draft);
  if (trigger.kind === 'date') {
    const instant = parseAtInstant(trigger.at);
    return instant !== undefined && instant > now ? [instant] : [];
  }
  if (trigger.kind === 'interval') {
    const seconds = Number(trigger.every_seconds);
    if (!Number.isFinite(seconds) || seconds <= 0) return [];
    return Array.from({ length: count }, (_, index) => now + seconds * 1_000 * (index + 1));
  }
  const parsed: ParsedCron | undefined = parseCronExpression(trigger.cron_expr);
  if (parsed === undefined) return [];
  const result: number[] = [];
  let cursor = now;
  for (let index = 0; index < count; index += 1) {
    const next = nextCronOccurrence(parsed, cursor, draft.timeZone);
    if (next === undefined) break;
    result.push(next);
    cursor = next;
  }
  return result;
}