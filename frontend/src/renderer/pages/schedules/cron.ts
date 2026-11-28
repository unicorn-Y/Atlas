/**
 * 五字段 cron 的解析、中文描述与“下一次触发”计算。
 *
 * 对应 DSH `ui-schedule/src/client/task-cron.ts` 的解析与描述核心，但 Atlas
 * 侧多做两件事：
 * 1. 自己实现 next-run（DSH 把调度交给 Host，前端只做描述）；
 * 2. 把表达式放到指定 IANA 时区里求值，包含 DST 空洞与重叠的处理。
 *
 * 支持 `*`、`a`、`a-b`、`*​/step`、`a-b/step`、`a/step` 与逗号列表；月份和
 * 星期接受三字母英文名（jan、mon…）。只接受 5 个字段（分 时 日 月 周），
 * 秒级 6 字段在 Atlas 后端可被 croniter 接受，但本 MVP 明确不支持并会给出
 * 校验错误。
 *
 * 日/周语义沿用 Vixie cron：两个字段里只要有任意一个以 `*` 开头，就要求两边
 * 同时命中（交集）；否则只要任一命中（并集）。这正是 DSH 注释里描述的 Host
 * 语义。
 */

import { localizeTable, t } from '../../services/i18n';
import { isoWeekday, wallTimeToInstant, zoneWallTime } from './time-zone.ts';

export interface CronField {
  /** 去重后的升序匹配值；周日 7 折叠为 0。 */
  readonly values: readonly number[];
  /** 字段文本是否以 `*` 开头（Vixie 的 DOM_STAR/DOW_STAR 测试）。 */
  readonly starred: boolean;
  /** 匹配集合是否覆盖该字段的全部取值。 */
  readonly full: boolean;
  /** `starred && full`：真正“不限制”的字段。 */
  readonly unrestricted: boolean;
}

export interface ParsedCron {
  readonly minutes: CronField;
  readonly hours: CronField;
  readonly daysOfMonth: CronField;
  readonly months: CronField;
  readonly daysOfWeek: CronField;
}

interface FieldSpec {
  readonly label: string;
  readonly min: number;
  readonly max: number;
  /** 归一化后应有的不同取值数量。 */
  readonly distinct: number;
  readonly names?: Readonly<Record<string, number>>;
  readonly fold?: (value: number) => number;
}

const MONTH_NAMES: Readonly<Record<string, number>> = {
  jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6,
  jul: 7, aug: 8, sep: 9, oct: 10, nov: 11, dec: 12,
};
const WEEKDAY_NAMES: Readonly<Record<string, number>> = {
  sun: 0, mon: 1, tue: 2, wed: 3, thu: 4, fri: 5, sat: 6,
};

const MINUTE_SPEC: FieldSpec = localizeTable({ label: '分钟', min: 0, max: 59, distinct: 60 });
const HOUR_SPEC: FieldSpec = localizeTable({ label: '小时', min: 0, max: 23, distinct: 24 });
const DAY_SPEC: FieldSpec = localizeTable({ label: '日', min: 1, max: 31, distinct: 31 });
const MONTH_SPEC: FieldSpec = localizeTable({ label: '月', min: 1, max: 12, distinct: 12, names: MONTH_NAMES });
const WEEKDAY_SPEC: FieldSpec = localizeTable({
  label: '星期', min: 0, max: 7, distinct: 7, names: WEEKDAY_NAMES,
  fold: (value) => (value === 7 ? 0 : value),
});

/** 最多向前搜索 8 年；2 月 30 日这类永不匹配的表达式会在这里停下。 */
const MAX_SEARCH_DAYS = 366 * 8;

function parseFieldNumber(text: string, spec: FieldSpec): number | undefined {
  const named = spec.names?.[text.toLowerCase()];
  if (named !== undefined) return named;
  if (!/^\d+$/.test(text)) return undefined;
  const value = Number(text);
  return value >= spec.min && value <= spec.max ? value : undefined;
}

function parseStep(text: string): number | undefined {
  if (!/^\d+$/.test(text)) return undefined;
  const step = Number(text);
  return Number.isSafeInteger(step) && step > 0 ? step : undefined;
}

function parseCronField(text: string, spec: FieldSpec): CronField | undefined {
  if (text === '' || !/^[0-9A-Za-z*,\-/]+$/.test(text)) return undefined;
  const starred = text.startsWith('*');
  const matched = new Set<number>();
  for (const part of text.split(',')) {
    const slash = part.split('/');
    if (slash.length > 2) return undefined;
    const base = slash[0];
    const step = slash.length === 2 ? parseStep(slash[1]) : 1;
    if (base === undefined || base === '' || step === undefined) return undefined;
    let start: number | undefined;
    let end: number | undefined;
    if (base === '*') {
      start = spec.min;
      end = spec.max;
    } else if (base.includes('-')) {
      const sides = base.split('-');
      if (sides.length !== 2) return undefined;
      start = parseFieldNumber(sides[0], spec);
      end = parseFieldNumber(sides[1], spec);
      if (start === undefined || end === undefined || start > end) return undefined;
    } else {
      start = parseFieldNumber(base, spec);
      if (start === undefined) return undefined;
      // `5/15` 表示从 5 开始、按 15 递增到字段上限；`5` 只匹配 5。
      end = slash.length === 2 ? spec.max : start;
    }
    for (let value = start; value <= end; value += step) {
      matched.add(spec.fold?.(value) ?? value);
    }
  }
  const values = [...matched].sort((left, right) => left - right);
  const full = values.length === spec.distinct;
  return { values, starred, full, unrestricted: starred && full };
}

/**
 * 解析一个五字段 cron 表达式。
 * @param expression 形如 `minute hour day-of-month month day-of-week` 的文本。
 * @returns 解析结果；Atlas 侧应当拒绝的表达式返回 undefined。
 */
export function parseCronExpression(expression: string): ParsedCron | undefined {
  const fields = expression.trim().split(/\s+/);
  if (fields.length !== 5 || fields.some((field) => field === '')) return undefined;
  const minutes = parseCronField(fields[0], MINUTE_SPEC);
  const hours = parseCronField(fields[1], HOUR_SPEC);
  const daysOfMonth = parseCronField(fields[2], DAY_SPEC);
  const months = parseCronField(fields[3], MONTH_SPEC);
  const daysOfWeek = parseCronField(fields[4], WEEKDAY_SPEC);
  if (minutes === undefined || hours === undefined || daysOfMonth === undefined
    || months === undefined || daysOfWeek === undefined) return undefined;
  return { minutes, hours, daysOfMonth, months, daysOfWeek };
}

function consecutiveRuns(values: readonly number[]): number[][] {
  const runs: number[][] = [];
  for (const value of values) {
    const run = runs[runs.length - 1];
    if (run !== undefined && run[run.length - 1] + 1 === value) run.push(value);
    else runs.push([value]);
  }
  return runs;
}

function twoDigits(value: number): string {
  return String(value).padStart(2, '0');
}

const WEEKDAY_LABELS: readonly string[] = localizeTable(['周一', '周二', '周三', '周四', '周五', '周六', '周日']);

function cronWeekdayText(values: readonly number[]): string {
  // cron 的 0=周日；换成 ISO 1..7 后连续区间才读得顺。
  const iso = values.map((value) => (value === 0 ? 7 : value)).sort((left, right) => left - right);
  const label = (day: number): string => WEEKDAY_LABELS[day - 1] ?? `周${day}`;
  return consecutiveRuns(iso).map((run) => run.length >= 3
    ? `${label(run[0])}至${label(run[run.length - 1])}`
    : run.map(label).join('、')).join('、');
}

function cronMonthText(values: readonly number[]): string {
  return values.length === 12 ? '' : `${values.map((month) => `${month}月`).join('、')}`;
}

function cronDayText(parsed: ParsedCron): { everyDay: boolean; text: string } {
  const months = cronMonthText(parsed.months.values);
  const weekdays = cronWeekdayText(parsed.daysOfWeek.values);
  const days = parsed.daysOfMonth.values.join('、');
  const monthPrefix = months === '' ? '' : `${months}的`;
  const dayOfMonth = parsed.daysOfMonth;
  const dayOfWeek = parsed.daysOfWeek;
  if (dayOfMonth.starred || dayOfWeek.starred) {
    if (dayOfMonth.full && dayOfWeek.full) {
      return { everyDay: true, text: months === '' ? t("每天") : t(`${months}的每天`) };
    }
    if (dayOfMonth.full) return { everyDay: false, text: t(`${monthPrefix}每${weekdays}`) };
    if (dayOfWeek.full) {
      return { everyDay: false, text: months === '' ? t(`每月 ${days} 日`) : t(`${months}的 ${days} 日`) };
    }
    return { everyDay: false, text: t(`${monthPrefix}${days} 日且每${weekdays}`) };
  }
  if (dayOfMonth.full || dayOfWeek.full) {
    return { everyDay: true, text: months === '' ? t("每天") : t(`${months}的每天`) };
  }
  return { everyDay: false, text: t(`${monthPrefix}${days} 日或每${weekdays}`) };
}

function cronHoursText(values: readonly number[]): string {
  const hours = values.map(twoDigits);
  const contiguous = values.length >= 2 && values[values.length - 1] - values[0] === values.length - 1;
  return contiguous ? `${hours[0]} 点至 ${hours[hours.length - 1]} 点` : `${hours.join('、')} 点`;
}

/** 一个覆盖整个字段等步长集合的步长（例如星号加 `/15` → 15）；否则 undefined。 */
export function cronFullRangeStep(values: readonly number[], min: number, max: number): number | undefined {
  if (values.length < 2) return undefined;
  if (values[0] !== min) return undefined;
  const step = values[1] - values[0];
  for (let index = 1; index < values.length; index += 1) {
    if (values[index] - values[index - 1] !== step) return undefined;
  }
  return values[values.length - 1] + step > max ? step : undefined;
}

function cronTimeText(parsed: ParsedCron): { interval: boolean; text: string } {
  const minuteStep = parsed.minutes.unrestricted
    ? undefined
    : cronFullRangeStep(parsed.minutes.values, 0, 59);
  if (parsed.hours.unrestricted) {
    if (parsed.minutes.unrestricted) return { interval: true, text: t("每分钟") };
    if (minuteStep !== undefined && minuteStep >= 2) {
      return { interval: true, text: t(`每 ${minuteStep} 分钟`) };
    }
    if (parsed.minutes.values.length === 1 && parsed.minutes.values[0] === 0) {
      return { interval: true, text: t("每小时") };
    }
    return { interval: false, text: t(`每小时的第 ${parsed.minutes.values.join('、')} 分钟`) };
  }
  const hoursText = cronHoursText(parsed.hours.values);
  if (parsed.minutes.unrestricted) {
    return { interval: false, text: t(`${hoursText}的每分钟`) };
  }
  if (minuteStep !== undefined && minuteStep >= 2) {
    return { interval: false, text: t(`${hoursText}每 ${minuteStep} 分钟`) };
  }
  const hourStep = cronFullRangeStep(parsed.hours.values, 0, 23);
  if (parsed.minutes.values.length === 1 && parsed.minutes.values[0] === 0
    && hourStep !== undefined && hourStep >= 2) {
    return { interval: true, text: t(`每 ${hourStep} 小时`) };
  }
  const hours = parsed.hours.values;
  const minutes = parsed.minutes.values;
  if (minutes.length === 1) {
    const minute = twoDigits(minutes[0]);
    const contiguous = hours.length >= 2
      && hours[hours.length - 1] - hours[0] === hours.length - 1;
    if (contiguous) return { interval: false, text: t(`${twoDigits(hours[0])}:${minute} 至 ${twoDigits(hours[hours.length - 1])}:${minute}`) };
    if (hours.length > 4) {
      return { interval: false, text: t(`${hours.map(twoDigits).join('、')} 点的 ${minute} 分`) };
    }
  }
  const times = hours.flatMap((hour) =>
    minutes.map((minute) => `${twoDigits(hour)}:${twoDigits(minute)}`));
  if (times.length <= 6) return { interval: false, text: times.join('、') };
  return { interval: false, text: t(`${hoursText}的第 ${minutes.join('、')} 分钟`) };
}

/**
 * 把一个解析后的 cron 规则写成一句中文。
 * @param parsed 解析结果。
 * @returns 例如 `每天 09:00`、`每周一至周五 09:00 至 17:00`、`每 15 分钟`。
 */
export function cronDescription(parsed: ParsedCron): string {
  const day = cronDayText(parsed);
  const time = cronTimeText(parsed);
  if (day.everyDay && time.interval) return time.text;
  return `${day.text} ${time.text}`;
}

/**
 * 直接描述一段 cron 文本；非法文本返回 undefined。
 * @param expression 五字段 cron。
 */
export function describeCronExpression(expression: string): string | undefined {
  const parsed = parseCronExpression(expression);
  return parsed === undefined ? undefined : cronDescription(parsed);
}

function cronDayMatches(parsed: ParsedCron, dayOfMonth: number, cronWeekday: number): boolean {
  const dayOfMonthMatch = parsed.daysOfMonth.values.includes(dayOfMonth);
  const dayOfWeekMatch = parsed.daysOfWeek.values.includes(cronWeekday);
  if (parsed.daysOfMonth.starred || parsed.daysOfWeek.starred) {
    // 任一侧以 `*` 开头：Host 要求两个字段同时命中。
    return dayOfMonthMatch && dayOfWeekMatch;
  }
  // 否则任一命中即可（Vixie cron 的并集语义）。
  return dayOfMonthMatch || dayOfWeekMatch;
}

/**
 * 计算严格晚于 `afterMs` 的下一次触发时刻。
 *
 * 先把起点推进到下一分钟，再按“时区里的日历日”逐日推进：只有日/月/星期命中
 * 的日期才会枚举小时与分钟，避免为稀疏规则做全量分钟扫描。每天的候选用
 * {@link wallTimeToInstant} 换算；落在春季跳变空洞里的墙钟会被跳过。
 * @param parsed 解析后的规则。
 * @param afterMs 起点 epoch 毫秒（不含）。
 * @param timeZone 规则解释所在的 IANA 时区。
 * @returns 下一次触发的 epoch 毫秒；8 年内没有匹配或时区非法时 undefined。
 */
export function nextCronOccurrence(
  parsed: ParsedCron,
  afterMs: number,
  timeZone: string,
): number | undefined {
  if (!Number.isFinite(afterMs)) return undefined;
  const start = Math.floor(afterMs / 60_000) * 60_000 + 60_000;
  const startWall = zoneWallTime(start, timeZone);
  if (startWall === undefined) return undefined;
  for (let dayOffset = 0; dayOffset <= MAX_SEARCH_DAYS; dayOffset += 1) {
    const dayDate = new Date(Date.UTC(startWall.year, startWall.month - 1, startWall.day + dayOffset));
    const year = dayDate.getUTCFullYear();
    const month = dayDate.getUTCMonth() + 1;
    const day = dayDate.getUTCDate();
    if (!parsed.months.values.includes(month)) continue;
    // cron 的星期是 0=周日；ISO 的 7 要折回 0。
    if (!cronDayMatches(parsed, day, isoWeekday(year, month, day) % 7)) continue;
    for (const hour of parsed.hours.values) {
      for (const minute of parsed.minutes.values) {
        const instant = wallTimeToInstant(
          { year, month, day, hour, minute, second: 0 }, timeZone,
        );
        if (instant !== undefined && instant >= start) return instant;
      }
    }
  }
  return undefined;
}

/**
 * 连续计算多次触发。
 * @param parsed 解析后的规则。
 * @param afterMs 起点 epoch 毫秒（不含）。
 * @param timeZone 规则解释所在的 IANA 时区。
 * @param count 需要的次数。
 */
export function cronOccurrences(
  parsed: ParsedCron,
  afterMs: number,
  timeZone: string,
  count: number,
): number[] {
  const result: number[] = [];
  let cursor = afterMs;
  for (let index = 0; index < count; index += 1) {
    const next = nextCronOccurrence(parsed, cursor, timeZone);
    if (next === undefined) break;
    result.push(next);
    cursor = next;
  }
  return result;
}