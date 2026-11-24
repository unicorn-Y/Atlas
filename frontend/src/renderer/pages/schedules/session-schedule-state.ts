/**
 * 一个会话关联的活跃计划任务投影。
 *
 * 对应 DSH `ui-schedule/src/client/session-schedule-state.ts` 的选择器部分。
 * DSH 还会把共享 catalog observable 通过 selector hook 暴露给 Sidebar/Header；
 * Atlas 没有同款 observable，本文件只保留纯函数选择器，React 侧由页面自己
 * 拉取 `/api/automations` 后调用。
 *
 * DSH 过滤 `target.kind !== 'new'`；Atlas 的对应字段是
 * `payload.conversation_id`，为空表示每次新建会话，因此不计入某个会话。
 */

import type { AtlasScheduleRecord } from './task-record.ts';
import { isAgentTurn, taskStatus } from './task-record.ts';

export interface SessionScheduleFacts {
  /** 该会话是否至少有一条活跃任务。 */
  readonly hasActive: boolean;
  /** 该会话的活跃任务，保持输入顺序。 */
  readonly records: readonly AtlasScheduleRecord[];
}

const NO_RECORDS: readonly AtlasScheduleRecord[] = [];

/**
 * 选出固定投递到某会话的活跃任务。
 * 只暂停/禁用、或投递目标为“每次新建会话”的任务不计入。
 * @param records 自动化记录。
 * @param conversationId 会话 id。
 */
export function selectSessionScheduleFacts(
  records: readonly AtlasScheduleRecord[],
  conversationId: string,
): SessionScheduleFacts {
  if (conversationId === '') return { hasActive: false, records: NO_RECORDS };
  const selected = records.filter((record) =>
    taskStatus(record) === 'active'
    && isAgentTurn(record)
    && (record.payload.conversation_id ?? '') === conversationId);
  return { hasActive: selected.length > 0, records: selected };
}

/**
 * 两个投影是否描述同一批活跃任务；让 Sidebar 行在别的会话变化时保持上一次渲染。
 */
export function sameSessionScheduleFacts(
  left: SessionScheduleFacts,
  right: SessionScheduleFacts,
): boolean {
  return left.hasActive === right.hasActive
    && left.records.length === right.records.length
    && left.records.every((record, index) => record === right.records[index]);
}