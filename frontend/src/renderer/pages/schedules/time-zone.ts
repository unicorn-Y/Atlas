/**
 * IANA 时区与墙钟时间换算：只依赖 Intl，不引入第三方时区库。
 *
 * 从 DSH 的 editor-timing / schedule-format 里提炼：那边的 Editor 依赖
 * `@deepseek-ai/dsh-util-time` 的 Cron/RRule，Atlas 不允许新增依赖，所以这里
 * 用 `Intl.DateTimeFormat.formatToParts` 复现“区域时间 ↔ 绝对时刻”的换算，
 * 并把 DST 的两种情况写清楚：
 * - 春季跳变（gap）：2:30 这种墙钟不存在，返回 undefined，调用方跳过当天；
 * - 秋季重叠（fold）：1:30 出现两次，取较早的一次，同一墙钟每天只触发一次。
 */

export interface ZoneWallTime {
  readonly year: number;
  readonly month: number;
  readonly day: number;
  readonly hour: number;
  readonly minute: number;
  readonly second: number;
}

const WALL_FORMATTERS = new Map<string, Intl.DateTimeFormat>();

function wallFormatter(timeZone: string): Intl.DateTimeFormat | undefined {
  const cached = WALL_FORMATTERS.get(timeZone);
  if (cached !== undefined) return cached;
  try {
    const formatter = new Intl.DateTimeFormat('en-US', {
      timeZone,
      hourCycle: 'h23',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
    WALL_FORMATTERS.set(timeZone, formatter);
    return formatter;
  } catch {
    return undefined;
  }
}

/** 浏览器/运行时的本机 IANA 时区；取不到时退回 UTC。 */
export function systemTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
}

/** 一个 IANA 时区名是否被当前运行时识别。 */
export function isValidTimeZone(timeZone: string): boolean {
  return timeZone !== '' && wallFormatter(timeZone) !== undefined;
}

/**
 * 某一绝对时刻在指定时区的墙钟字段。
 * @param atMs epoch 毫秒。
 * @param timeZone IANA 时区。
 * @returns 墙钟字段；时区非法时 undefined。
 */
export function zoneWallTime(atMs: number, timeZone: string): ZoneWallTime | undefined {
  const formatter = wallFormatter(timeZone);
  if (formatter === undefined || !Number.isFinite(atMs)) return undefined;
  const parts = formatter.formatToParts(atMs);
  const read = (type: Intl.DateTimeFormatPartTypes): number =>
    Number(parts.find((part) => part.type === type)?.value);
  const wall: ZoneWallTime = {
    year: read('year'),
    month: read('month'),
    day: read('day'),
    hour: read('hour'),
    minute: read('minute'),
    second: read('second'),
  };
  return Number.isFinite(wall.year) && Number.isFinite(wall.hour) ? wall : undefined;
}

/**
 * 指定时区在某一时刻的 UTC 偏移（毫秒）。
 * 做法：把该时刻的墙钟字段当作 UTC 再减去真实时刻。
 */
export function zoneOffsetMs(atMs: number, timeZone: string): number | undefined {
  const wall = zoneWallTime(atMs, timeZone);
  if (wall === undefined) return undefined;
  return Date.UTC(wall.year, wall.month - 1, wall.day, wall.hour, wall.minute, wall.second)
    - Math.floor(atMs / 1_000) * 1_000;
}

/**
 * 把指定时区的一段墙钟时间换成绝对时刻。
 *
 * 先用“墙钟当 UTC”的结果猜偏移，再用该时刻的偏移修正一次；最后把候选时刻
 * 格式化回墙钟核对。核对失败说明墙钟落在春季跳变的空洞里，返回 undefined。
 * 秋季重叠时第一次猜出的候选是较早的那次，因此天然选择第一次出现。
 * @param wall 墙钟字段（秒级）。
 * @param timeZone IANA 时区。
 * @returns epoch 毫秒，或墙钟不存在时 undefined。
 */
export function wallTimeToInstant(wall: ZoneWallTime, timeZone: string): number | undefined {
  const wallAsUtc = Date.UTC(
    wall.year, wall.month - 1, wall.day, wall.hour, wall.minute, wall.second,
  );
  if (!Number.isFinite(wallAsUtc)) return undefined;
  const firstOffset = zoneOffsetMs(wallAsUtc, timeZone);
  if (firstOffset === undefined) return undefined;
  let candidate = wallAsUtc - firstOffset;
  const candidateOffset = zoneOffsetMs(candidate, timeZone);
  if (candidateOffset !== undefined && candidateOffset !== firstOffset) {
    candidate = wallAsUtc - candidateOffset;
  }
  const check = zoneWallTime(candidate, timeZone);
  if (check === undefined
    || check.year !== wall.year || check.month !== wall.month || check.day !== wall.day
    || check.hour !== wall.hour || check.minute !== wall.minute || check.second !== wall.second) {
    return undefined;
  }
  return candidate;
}

/**
 * ISO 周几（周一 1 … 周日 7）。
 * @param year 公历年。
 * @param month 公历月（1-12）。
 * @param day 公历日。
 */
export function isoWeekday(year: number, month: number, day: number): number {
  return (new Date(Date.UTC(year, month - 1, day)).getUTCDay() + 6) % 7 + 1;
}

/**
 * 某一绝对时刻在指定时区的可读文本。
 * @param atMs epoch 毫秒。
 * @param timeZone IANA 时区。
 * @param locale 区域标签。
 */
export function formatInstantInZone(atMs: number, timeZone: string, locale = 'zh-CN'): string {
  try {
    return new Intl.DateTimeFormat(locale, {
      timeZone,
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      hourCycle: 'h23',
    }).format(atMs);
  } catch {
    return new Date(atMs).toISOString();
  }
}

/**
 * 时区当前的 UTC 偏移文本，例如 `UTC+08:00`、`UTC-04:00`。
 * @param timeZone IANA 时区。
 * @param atMs 参考时刻。
 * @returns 偏移文本；时区非法时 undefined。
 */
export function zoneOffsetLabel(timeZone: string, atMs: number): string | undefined {
  const offsetMs = zoneOffsetMs(atMs, timeZone);
  if (offsetMs === undefined) return undefined;
  const totalMinutes = Math.round(offsetMs / 60_000);
  const sign = totalMinutes < 0 ? '-' : '+';
  const absolute = Math.abs(totalMinutes);
  const hours = String(Math.floor(absolute / 60)).padStart(2, '0');
  const minutes = String(absolute % 60).padStart(2, '0');
  return `UTC${sign}${hours}:${minutes}`;
}