import { localizeTable, t } from '../../services/i18n';
/**
 * 计划任务的中文展示格式。
 *
 * 对应 DSH `ui-schedule/src/client/schedule-format.ts` 的浏览器安全子集：
 * `formatScheduleFrequency`、`formatScheduleAbsolute`、`formatScheduleRelative`、
 * `nextRunParts`、`zoneLabel`、`zoneChoices`、`orderScheduleRecords` 全部保留，
 * 文案改成中文，数据源从 `ScheduleRecord` 换成 Atlas `AtlasScheduleRecord`。
 *
 * 没有移植的部分：`frequency-locales.ts` / `task-manager-locales.ts` 那套
 * 字典系统（Atlas 页面直接写中文）、delivery floor 的 `formatAvailableAt`
 * （Atlas 自动化没有 delivery floor 字段）。
 */

import { cronDescription, parseCronExpression } from './cron.ts';
import type { AtlasScheduleRecord } from './task-record.ts';
import { taskNextRunAt, taskName } from './task-record.ts';
import { isValidTimeZone, systemTimeZone, zoneOffsetLabel, zoneOffsetMs } from './time-zone.ts';

export { recordTimeZone, taskName } from './task-record.ts';

const SECOND_MS = 1_000;
const WEEKDAY_LABELS: readonly string[] = localizeTable(['周一', '周二', '周三', '周四', '周五', '周六', '周日']);
const FALLBACK_ZONES: readonly string[] = ['UTC'];

const UNIT_SECONDS: readonly { unit: string; seconds: number }[] = localizeTable([
  { unit: '天', seconds: 86_400 },
  { unit: '小时', seconds: 3_600 },
  { unit: '分钟', seconds: 60 },
  { unit: '秒', seconds: 1 },
]);

function twoDigits(value: number): string {
  return String(value).padStart(2, '0');
}

/**
 * 把 ISO 周几（周一 1 … 周日 7）写成中文列表。
 * @param weekdays 存储里的唯一升序 ISO 周几。
 */
export function formatWeekdays(weekdays: readonly number[]): string {
  return weekdays.map((weekday) => WEEKDAY_LABELS[weekday - 1] ?? `周${weekday}`).join('、');
}

function formatInterval(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return t("固定间隔");
  for (const candidate of UNIT_SECONDS) {
    if (seconds % candidate.seconds !== 0) continue;
    const value = seconds / candidate.seconds;
    if (value === 1) return t(`每${candidate.unit}`);
    return t(`每 ${value} ${candidate.unit}`);
  }
  return t(`每 ${seconds} 秒`);
}

/**
 * 一条记录的频率描述；规则的时区与浏览器时区不同时补上时区标签。
 *
 * cron 能解析时用 {@link cronDescription} 的中文句子（如 `每天 09:00`）；
 * 解析不了时保留原文，避免把用户手写的规则描述错。
 * @param record 自动化记录。
 * @param now 参考时刻（时区偏移与年份）。
 * @param hostZone 浏览器/宿主时区；与规则时区相同则省略时区后缀。
 */
export function formatScheduleFrequency(
  record: Pick<AtlasScheduleRecord, 'trigger'>,
  now = Date.now(),
  hostZone = systemTimeZone(),
): string {
  const trigger = record.trigger;
  if (trigger.kind === 'date') return t("执行一次");
  if (trigger.kind === 'interval') {
    return formatInterval(Number(trigger.every_seconds ?? 0));
  }
  if (trigger.kind === 'event') return trigger.event_path ? `事件触发：${trigger.event_path}` : '事件触发';
  if (trigger.kind === 'webhook') return t("Webhook 触发");
  if (trigger.kind !== 'cron') return t("自定义规则");
  const expression = trigger.cron_expr ?? '';
  const parsed = parseCronExpression(expression);
  const rule = parsed === undefined ? `自定义 cron：${expression}` : cronDescription(parsed);
  const timeZone = (trigger.tz ?? '').trim();
  if (timeZone === '' || timeZone === hostZone) return rule;
  return `${rule}（${zoneLabel(timeZone, now)}）`;
}

/**
 * 目标时刻的绝对文本（设备时区）。
 *
 * 中文按设计不写年份（`9月19日 15:51`），英文写年份；其他语言沿用英文策略，
 * 避免一个可能排在一年后的目标悄悄丢掉年份。无法解析时原样返回。
 * @param scheduledAt 后端返回的 ISO 时间。
 * @param locale BCP-47 区域标签。
 * @param timeZone 展示时区（IANA）；默认设备时区，显式传入可做到与宿主机时区无关。
 */
export function formatScheduleAbsolute(
  scheduledAt: string,
  locale = 'zh-CN',
  timeZone: string = systemTimeZone(),
): string {
  const at = Date.parse(scheduledAt);
  if (Number.isNaN(at)) return scheduledAt;
  const language = locale.toLowerCase().replace(/-.*$/, '');
  const withYear = language !== 'zh';
  return new Intl.DateTimeFormat(locale, {
    ...(withYear ? { year: 'numeric' as const } : {}),
    ...(isValidTimeZone(timeZone) ? { timeZone } : {}),
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).format(at);
}

/**
 * 目标时刻的相对文本。
 * @param scheduledAt 后端返回的 ISO 时间。
 * @param now 当前 epoch 毫秒。
 * @returns `还有 2 小时` / `已过 3 分钟` / `现在`。
 */
export function formatScheduleRelative(scheduledAt: string, now: number): string {
  const target = Date.parse(scheduledAt);
  if (Number.isNaN(target)) return '';
  const difference = target - now;
  if (difference === 0) return t("现在");
  const absoluteSeconds = Math.abs(difference) / SECOND_MS;
  const selected = UNIT_SECONDS.find((candidate) => absoluteSeconds >= candidate.seconds)
    ?? UNIT_SECONDS[UNIT_SECONDS.length - 1];
  const value = Math.max(1, difference > 0
    ? Math.ceil(absoluteSeconds / selected.seconds)
    : Math.floor(absoluteSeconds / selected.seconds));
  return difference > 0 ? `还有 ${value} ${selected.unit}` : `已过 ${value} ${selected.unit}`;
}

/**
 * 下一行“绝对时间（相对时间）”的两段文本。
 * @param scheduledAt 后端返回的 ISO 时间。
 * @param now 当前 epoch 毫秒。
 * @param locale 区域标签。
 * @param timeZone 展示时区（IANA）；默认设备时区。
 */
export function nextRunParts(
  scheduledAt: string,
  now: number,
  locale = 'zh-CN',
  timeZone: string = systemTimeZone(),
): { readonly absolute: string; readonly relative: string } {
  return {
    absolute: formatScheduleAbsolute(scheduledAt, locale, timeZone),
    relative: `(${formatScheduleRelative(scheduledAt, now)})`,
  };
}

/**
 * 时区标签：当前 UTC 偏移 + ICU 本地化名称。
 * @param zone IANA 时区。
 * @param at 参考时刻。
 * @returns 例如 `UTC+08:00 · 中国标准时间`；ICU 叫不出名字时只给偏移。
 */
export function zoneLabel(zone: string, at = Date.now()): string {
  const offset = zoneOffsetLabel(zone, at);
  try {
    const name = new Intl.DateTimeFormat('zh-CN', {
      timeZone: zone, timeZoneName: 'longGeneric',
    }).formatToParts(at).find((part) => part.type === 'timeZoneName')?.value;
    if (offset === undefined) return name ?? zone;
    return name === undefined || /^(?:GMT|UTC)/.test(name) ? offset : `${offset} · ${name}`;
  } catch {
    return offset === undefined ? zone : `${offset} · ${zone}`;
  }
}

function timeZoneInventory(): readonly string[] | undefined {
  try {
    return Intl.supportedValuesOf('timeZone');
  } catch {
    // 枚举是可选能力；没有时退回最小集合。
    return undefined;
  }
}

/** 每个时区一年只变两次偏移，按小时缓存菜单顺序，避免每次按键都重排 400+ 个时区。 */
const ZONE_CHOICE_CACHE = new Map<string, readonly string[]>();

/**
 * 时区菜单的顺序：宿主时区在最前，其余按当前 UTC 偏移、再按 id 排序。
 * 规则里存的别名即使不在运行时清单里也会追加上去，避免保存后菜单里消失。
 * @param stored 当前规则存储的时区。
 * @param system 宿主时区。
 * @param at 参考时刻。
 */
export function zoneChoices(stored: string, system: string, at = Date.now()): readonly string[] {
  const cacheKey = `${stored}|${system}|${Math.floor(at / 3_600_000)}`;
  const cached = ZONE_CHOICE_CACHE.get(cacheKey);
  if (cached !== undefined) return cached;
  const inventory = timeZoneInventory();
  const zones = inventory === undefined ? FALLBACK_ZONES : [...FALLBACK_ZONES, ...inventory];
  const choices = [...new Set([...zones, stored])].filter((zone) => zone !== '' && zone !== system);
  const ordered = choices
    .map((zone) => ({ zone, offset: zoneOffsetMs(at, zone) ?? Number.POSITIVE_INFINITY }))
    .sort((left, right) => {
      if (left.offset !== right.offset) return left.offset - right.offset;
      return left.zone < right.zone ? -1 : 1;
    })
    .map((entry) => entry.zone);
  const result = [system, ...ordered];
  if (ZONE_CHOICE_CACHE.size >= 64) ZONE_CHOICE_CACHE.clear();
  ZONE_CHOICE_CACHE.set(cacheKey, result);
  return result;
}

/**
 * 逾期记录排最前，其余按目标时间升序；同刻保持输入顺序。
 * 没有下一次运行时间的记录排最后。
 * @param records 待排序记录（不修改输入）。
 * @param now 当前 epoch 毫秒。
 */
export function orderScheduleRecords<T extends Pick<AtlasScheduleRecord, 'next_run_at' | 'state'>>(
  records: readonly T[],
  now: number,
): T[] {
  return records
    .map((record, index) => ({ record, index, at: Date.parse(taskNextRunAt(record)) }))
    .sort((left, right) => {
      const leftKnown = Number.isFinite(left.at);
      const rightKnown = Number.isFinite(right.at);
      if (leftKnown !== rightKnown) return leftKnown ? -1 : 1;
      if (!leftKnown) return left.index - right.index;
      const leftOverdue = left.at <= now;
      const rightOverdue = right.at <= now;
      if (leftOverdue !== rightOverdue) return Number(rightOverdue) - Number(leftOverdue);
      return left.at - right.at || left.index - right.index;
    })
    .map(({ record }) => record);
}

/** 给列表行一个可访问名称；名称空时退回 id。 */
export function scheduleRowLabel(record: Pick<AtlasScheduleRecord, 'name' | 'id'>): string {
  return taskName(record);
}

/** 把 `HH:MM` 规范成两位；用于编辑器预览。 */
export function normalizeClockText(value: string): string {
  const match = /^(\d{1,2}):(\d{2})$/.exec(value.trim());
  if (match === null) return value;
  return `${twoDigits(Number(match[1]))}:${match[2]}`;
}