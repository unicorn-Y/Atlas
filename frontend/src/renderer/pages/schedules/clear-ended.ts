/**
 * 批量清理“已结束”任务的能力开关。
 *
 * DSH `clear-ended.ts` 通过 `removeInactive()` + 重新读取 catalog 实现 Host 级
 * 批量删除；Atlas `/api/automations` 没有对应接口，AutomationRecord 也没有
 * `ended` 状态（只有 enabled/paused/state.paused_reason）。因此本 MVP 不提供
 * 该动作，页面会渲染一个禁用入口并显示下面这句原因。
 */

/** 后端是否提供批量删除“已结束”任务的接口。 */
export const CLEAR_ENDED_SUPPORTED = false;

/** 禁用入口上显示的原因。 */
export const CLEAR_ENDED_DISABLED_REASON =
  '后端 /api/automations 没有批量删除已结束任务的接口，请逐条删除。';

/**
 * DSH `createClearEnded` 的替身：能力不可用时总是返回失败结果。
 * 保留这个形状，等后端补上批量接口后可以只替换实现，不改调用方。
 */
export async function clearEndedUnavailable(): Promise<{ readonly cleared: false }> {
  return { cleared: false };
}