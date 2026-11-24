/** 相对时间文本的参考时钟。 */
import { useEffect, useState } from 'react';

/**
 * 相对时间文本的刷新周期。
 *
 * 文本只写到秒/分/时/天，半分钟刷新一次就能保持粒度正确，又不会让挂载中的
 * 页面每帧重渲染。
 */
export const RELATIVE_CLOCK_PERIOD_MS = 30_000;

/** 定时器最长延迟，约 24.8 天；更远的 wakeAt 交给周期刷新。 */
const TIMER_LIMIT_MS = 2 ** 31 - 1;

/**
 * 当前 epoch 毫秒，按固定周期重新采样。
 *
 * 对应 DSH `ui-schedule/src/client/relative-clock.ts`：相对时长要按“渲染那一刻”
 * 读，而不是组件挂载时读；页面跨过一次投递后不会一直显示旧的目标时间。
 *
 * `wakeAt` 允许某个状态结束时额外采样一次（例如一次性的执行时刻），已经过去
 * 的时刻会立即采样；超出定时器上限的时刻留给周期刷新。
 * @param periodMs 刷新周期。
 * @param wakeAt 额外采样时刻（epoch 毫秒）。
 */
export function useRelativeClock(periodMs: number = RELATIVE_CLOCK_PERIOD_MS, wakeAt?: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => { setNow(Date.now()); }, periodMs);
    return () => { clearInterval(timer); };
  }, [periodMs]);
  useEffect(() => {
    if (wakeAt === undefined || wakeAt - Date.now() > TIMER_LIMIT_MS) return undefined;
    const timer = setTimeout(() => { setNow(Math.max(Date.now(), wakeAt)); }, Math.max(0, wakeAt - Date.now()));
    return () => { clearTimeout(timer); };
  }, [wakeAt]);
  return now;
}