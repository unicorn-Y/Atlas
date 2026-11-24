/**
 * Atlas 自动化记录里与“计划任务”相关的窄化视图。
 *
 * 对应 DSH `ui-schedule/src/client/task-record.ts`：那边围绕
 * `ScheduleCatalogEntry` 读取 title/prompt/scheduledAt，这边改为读取
 * `/api/automations` 的 `AutomationRecord`（trigger/payload/state）。调度本身
 * 仍由后端拥有，这里只做展示与编辑器需要的纯投影。
 */

import { parseCronExpression } from './cron.ts';
import type { ParsedCron } from './cron.ts';

/** 后端 `/api/automations` 的 trigger 节（字段冻结于 automation/store.py）。 */
export interface AtlasTrigger {
  readonly kind: string;
  readonly cron_expr?: string;
  readonly tz?: string;
  readonly every_seconds?: number;
  readonly at?: string;
  readonly event_path?: string;
  readonly event_glob?: string;
  readonly event_debounce?: number;
}

/** 后端 `/api/automations` 的 payload 节。 */
export interface AtlasPayload {
  readonly kind?: string;
  readonly message?: string;
  readonly agent_id?: string;
  readonly conversation_id?: string;
  readonly model?: string;
  readonly permission_preset?: string;
  readonly [key: string]: unknown;
}

/** 后端 `/api/automations` 的 state 运行投影。 */
export interface AtlasAutomationState {
  readonly next_run_at?: string;
  readonly last_run_at?: string;
  readonly last_status?: string;
  readonly last_error?: string;
  readonly consecutive_errors?: number;
  readonly paused_reason?: string;
}

/** `/api/automations` 返回的一条记录（含 `_project` 附加的 next_run_at）。 */
export interface AtlasScheduleRecord {
  readonly id: string;
  readonly name: string;
  readonly enabled: boolean;
  readonly owner_agent_id?: string;
  readonly created_at?: string;
  readonly updated_at?: string;
  readonly trigger: AtlasTrigger;
  readonly payload: AtlasPayload;
  readonly delivery?: { readonly mode?: string; readonly channel?: string; readonly target?: string };
  readonly policy?: {
    readonly missed_run?: string;
    readonly max_catchup?: number;
    readonly delete_after_run?: boolean;
    readonly consecutive_error_disable?: number;
  };
  readonly state?: AtlasAutomationState;
  /** `_project` 计算的展示值；禁用时为空字符串。 */
  readonly next_run_at?: string | null;
  readonly last_run_at?: string | null;
  readonly last_status?: string | null;
}

/** 编辑器可完整往返的触发类型；event/webhook 不属于“定时任务”。 */
export type SchedulableTriggerKind = 'cron' | 'interval' | 'date';

/** DSH `hostFrequencyKind` 的 Atlas 对应物。 */
export type FrequencyKind = 'once' | 'minutely' | 'hourly' | 'daily' | 'weekly' | 'monthly' | 'advanced';

export type TaskStatus = 'active' | 'paused' | 'disabled';

/** 任务展示名；后端保证 name 非空，仍兜底到 id。 */
export function taskName(record: Pick<AtlasScheduleRecord, 'name' | 'id'>): string {
  return record.name.trim() === '' ? record.id : record.name;
}

/** 任务指令正文（`payload.message`）。 */
export function taskPrompt(record: Pick<AtlasScheduleRecord, 'payload'>): string {
  return record.payload.message ?? '';
}

/** 任务指令的第一行，用作卡片副标题。 */
export function taskPromptFirstLine(record: Pick<AtlasScheduleRecord, 'payload'>): string {
  const prompt = taskPrompt(record).trim();
  return prompt.split(/\r?\n/, 1)[0] ?? '';
}

/** 是否为 agent_turn 自动化；heartbeat/script 不归本页编辑。 */
export function isAgentTurn(record: Pick<AtlasScheduleRecord, 'payload'>): boolean {
  return (record.payload.kind ?? 'agent_turn') === 'agent_turn';
}

/**
 * 下一次运行时刻。
 *
 * 优先用 `/api/automations` 的 `_project` 值（禁用时为空）；没有投影时读
 * `state.next_run_at`。DSH 还会叠加 delivery floor，Atlas 没有这个字段。
 */
export function taskNextRunAt(record: Pick<AtlasScheduleRecord, 'next_run_at' | 'state'>): string {
  const projected = record.next_run_at ?? '';
  if (projected !== '') return projected;
  return record.state?.next_run_at ?? '';
}

/** 上一次运行时刻（展示用）。 */
export function taskLastRunAt(record: Pick<AtlasScheduleRecord, 'last_run_at' | 'state'>): string {
  const projected = record.last_run_at ?? '';
  if (projected !== '') return projected;
  return record.state?.last_run_at ?? '';
}

/** 暂停/启用状态；后端的 pause 写 `state.paused_reason`，不翻转 enabled。 */
export function taskStatus(record: Pick<AtlasScheduleRecord, 'enabled' | 'state'>): TaskStatus {
  if (!record.enabled) return 'disabled';
  return record.state?.paused_reason ? 'paused' : 'active';
}

/** 触发类型是否被 Timing 编辑器支持。 */
export function isSchedulableTrigger(trigger: Pick<AtlasTrigger, 'kind'>): trigger is AtlasTrigger & { kind: SchedulableTriggerKind } {
  return trigger.kind === 'cron' || trigger.kind === 'interval' || trigger.kind === 'date';
}

function singleValue(field: { readonly values: readonly number[] }): number | undefined {
  return field.values.length === 1 ? field.values[0] : undefined;
}

/** cron 表达式能否无损落进某个引导频率；否则 advanced。 */
function cronFrequencyKind(expression: string): FrequencyKind {
  const parsed: ParsedCron | undefined = parseCronExpression(expression);
  if (parsed === undefined) return 'advanced';
  const minute = singleValue(parsed.minutes);
  const hour = singleValue(parsed.hours);
  const otherDaysFree = parsed.daysOfMonth.unrestricted && parsed.months.unrestricted;
  if (minute !== undefined && hour !== undefined && otherDaysFree) {
    if (parsed.daysOfWeek.unrestricted) return 'daily';
    if (!parsed.daysOfWeek.starred && parsed.daysOfWeek.values.length > 0
      && parsed.daysOfWeek.values.length < 7) return 'weekly';
  }
  if (minute !== undefined && hour !== undefined && parsed.months.unrestricted
    && parsed.daysOfWeek.unrestricted && !parsed.daysOfMonth.starred
    && parsed.daysOfMonth.values.length === 1 && !parsed.daysOfMonth.full) {
    return 'monthly';
  }
  const hourStep = parsed.minutes.values.length === 1 && parsed.minutes.values[0] === 0
    ? cronStep(parsed.hours.values, 0, 23)
    : undefined;
  if (parsed.months.unrestricted && parsed.daysOfMonth.unrestricted
    && parsed.daysOfWeek.unrestricted && hourStep !== undefined) {
    return 'hourly';
  }
  const minuteStep = cronStep(parsed.minutes.values, 0, 59);
  if (parsed.months.unrestricted && parsed.daysOfMonth.unrestricted
    && parsed.daysOfWeek.unrestricted && parsed.hours.unrestricted
    && minuteStep !== undefined) {
    return 'minutely';
  }
  return 'advanced';
}

function cronStep(values: readonly number[], min: number, max: number): number | undefined {
  if (values.length < 2 || values[0] !== min) return undefined;
  const step = values[1] - values[0];
  for (let index = 1; index < values.length; index += 1) {
    if (values[index] - values[index - 1] !== step) return undefined;
  }
  return values[values.length - 1] + step > max ? step : undefined;
}

/**
 * 一条记录对应的引导频率。
 *
 * - `date` → once；
 * - `interval` 能整除 3600/60 时 → hourly/minutely，否则 advanced（保留原规则）；
 * - `cron` 能识别成固定钟点/星期/月日时 → daily/weekly/monthly，识别不了就是
 *   advanced，原文留在编辑器里；
 * - event/webhook → advanced（编辑器会禁用并说明原因）。
 */
export function triggerFrequencyKind(record: Pick<AtlasScheduleRecord, 'trigger'>): FrequencyKind {
  const trigger = record.trigger;
  if (trigger.kind === 'date') return 'once';
  if (trigger.kind === 'interval') {
    const seconds = Number(trigger.every_seconds ?? 0);
    if (!Number.isSafeInteger(seconds) || seconds <= 0) return 'advanced';
    if (seconds % 3_600 === 0) return 'hourly';
    if (seconds % 60 === 0) return 'minutely';
    return 'advanced';
  }
  if (trigger.kind === 'cron') return cronFrequencyKind(trigger.cron_expr ?? '');
  return 'advanced';
}

/** 记录的规则时区；interval/date 没有规则时区。 */
export function recordTimeZone(record: Pick<AtlasScheduleRecord, 'trigger'>): string | undefined {
  if (record.trigger.kind !== 'cron') return undefined;
  const zone = (record.trigger.tz ?? '').trim();
  return zone === '' ? undefined : zone;
}