/**
 * 一条计划任务在会话视图里的只读投影。
 *
 * 对应 DSH `ui-schedule/src/client/schedule-turn.ts` 的“Turn 级 created-task
 * 卡片”概念。DSH 通过 `schedule_create` 工具的结算结果和 Conversation Node
 * 累加器拿到任务；Atlas 后端没有这个工具，会话渲染文件（MessageThread 等）
 * 也不在本任务的写入范围内，因此这里只保留纯投影：
 *
 * - `projectScheduledTurn` 把一条 `AutomationRecord` 变成卡片需要的字段；
 * - `scheduleTasksForConversation` 选出某个会话关联的只读卡片。
 *
 * DSH 的 `scheduleTurnDefinition`（事件累加器）与 `SCHEDULE_CREATE_TOOL`
 * 常量未移植，等 Atlas 出现对应工具或会话卡片插槽时再接。
 */

import { t } from '../../services/i18n';
import type { AtlasScheduleRecord, TaskStatus } from './task-record.ts';
import {
  isAgentTurn, taskLastRunAt, taskName, taskNextRunAt, taskPrompt, taskPromptFirstLine, taskStatus,
} from './task-record.ts';
import { formatScheduleFrequency, nextRunParts } from './schedule-format.ts';

/** 卡片渲染所需的不可变字段。 */
export interface ScheduledTurnProjection {
  readonly taskId: string;
  readonly title: string;
  readonly prompt: string;
  readonly promptFirstLine: string;
  readonly status: TaskStatus;
  readonly frequency: string;
  /** 为空表示没有排期（禁用、已完成或后端未算出）。 */
  readonly nextRunAt: string;
  readonly nextRunAbsolute: string;
  readonly nextRunRelative: string;
  readonly lastRunAt: string;
  readonly lastStatus: string;
  readonly conversationId: string;
}

function lastStatus(record: AtlasScheduleRecord): string {
  return record.last_status ?? record.state?.last_status ?? '';
}

/**
 * 把一条自动化记录投影成会话卡片；不是 `agent_turn` 或没有指令时返回 undefined。
 *
 * 与 DSH 一致：失败/不完整的结果不渲染卡片，而不是渲染半张空卡。
 * @param record 自动化记录。
 * @param now 参考时刻，用于相对时间。
 * @param hostZone 浏览器时区，频率文本据此省略或补上时区。
 */
export function projectScheduledTurn(
  record: AtlasScheduleRecord,
  now = Date.now(),
  hostZone?: string,
): ScheduledTurnProjection | undefined {
  const prompt = taskPrompt(record);
  if (!isAgentTurn(record) || prompt.trim() === '') return undefined;
  const nextRunAt = taskNextRunAt(record);
  const nextRun = nextRunAt === ''
    ? { absolute: '未排期', relative: '' }
    : nextRunParts(nextRunAt, now);
  return {
    taskId: record.id,
    title: taskName(record),
    prompt,
    promptFirstLine: taskPromptFirstLine(record),
    status: taskStatus(record),
    frequency: formatScheduleFrequency(record, now, hostZone),
    nextRunAt,
    nextRunAbsolute: nextRun.absolute,
    nextRunRelative: nextRun.relative,
    lastRunAt: taskLastRunAt(record),
    lastStatus: lastStatus(record),
    conversationId: record.payload.conversation_id ?? '',
  };
}

/**
 * 某个会话关联的全部只读卡片，按下一次运行时间升序。
 * @param records 自动化记录。
 * @param conversationId 会话 id；只匹配 payload.conversation_id。
 * @param now 参考时刻。
 * @param hostZone 浏览器时区。
 */
export function scheduleTasksForConversation(
  records: readonly AtlasScheduleRecord[],
  conversationId: string,
  now = Date.now(),
  hostZone?: string,
): ScheduledTurnProjection[] {
  return records
    .filter((record) => (record.payload.conversation_id ?? '') === conversationId)
    .map((record) => projectScheduledTurn(record, now, hostZone))
    .filter((projection): projection is ScheduledTurnProjection => projection !== undefined)
    .sort((left, right) => {
      const leftAt = Date.parse(left.nextRunAt);
      const rightAt = Date.parse(right.nextRunAt);
      if (Number.isNaN(leftAt) !== Number.isNaN(rightAt)) return Number.isNaN(leftAt) ? 1 : -1;
      if (Number.isNaN(leftAt)) return 0;
      return leftAt - rightAt;
    });
}

/** 卡片上的一句话运行结果（最近一次）。 */
export function scheduledTurnOutcome(projection: ScheduledTurnProjection): string {
  if (projection.lastStatus === '') return t("尚未运行");
  return t(`上次运行：${projection.lastStatus}`);
}