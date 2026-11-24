/**
 * Whole-session totals from host projections that survive client paging.
 *
 * The DeepSeek harness exposes a turn/step/wall-time projection and a token
 * usage projection; Atlas has no equivalent host projection today, so this is a
 * pure adapter kept for parity and for callers that already hold both numbers.
 */

import type { StatsTotals } from './stats-aggregate';

/** Whole-log turn/step and wall-time projection. */
export interface StatsSessionProjection {
  readonly turns: number;
  readonly steps: number;
  readonly llmMs: number;
  readonly toolMs: number;
  readonly ttftSteps: number;
  readonly ttftMs: number;
  readonly decodeMs: number;
  readonly decodeTokens: number;
}

/** Whole-log prompt and output token projection. */
export interface StatsTokenUsageProjection {
  readonly uncachedInputTokens: number;
  readonly cacheReadTokens: number;
  readonly cacheWriteTokens: number;
  readonly outputTokens: number;
}

/**
 * Map the whole-session stats and token-usage projections onto the totals row.
 * @param stats - whole-log turn/step and wall-time projection.
 * @param usage - whole-log prompt and output token projection.
 * @returns totals over the complete session, or null while either projection is absent.
 */
export function totalsFromProjections(
  stats: StatsSessionProjection | undefined,
  usage: StatsTokenUsageProjection | undefined,
): StatsTotals | null {
  if (stats === undefined || usage === undefined) return null;
  const context = usage.uncachedInputTokens + usage.cacheReadTokens + usage.cacheWriteTokens;
  const active = stats.steps === 0 ? null : stats.llmMs + stats.toolMs;
  return {
    turnCount: stats.turns,
    stepCount: stats.steps,
    context: stats.steps === 0 ? null : context,
    output: stats.steps === 0 ? null : usage.outputTokens,
    cacheHit: context > 0 ? Math.min(1, usage.cacheReadTokens / context) : null,
    cacheRead: stats.steps === 0 ? null : usage.cacheReadTokens,
    cacheWrite: stats.steps === 0 ? null : usage.cacheWriteTokens,
    cacheContext: stats.steps === 0 ? null : context,
    ttft: stats.ttftSteps === 0 ? null : stats.ttftMs,
    ttftPending: 0,
    model: stats.steps === 0 ? null : stats.llmMs,
    modelPending: 0,
    tps: stats.steps > 0 && stats.decodeMs > 0 ? stats.decodeTokens / (stats.decodeMs / 1_000) : null,
    tool: stats.steps === 0 ? null : stats.toolMs,
    toolPending: 0,
    toolWall: stats.steps === 0 ? null : stats.toolMs,
    // Whole-session wall is not projected yet; model + tool is the documented substitute.
    wall: active,
  };
}