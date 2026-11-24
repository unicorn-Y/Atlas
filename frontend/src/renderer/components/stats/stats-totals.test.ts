import { describe, expect, it } from 'vitest';
import { totalsFromProjections } from './stats-totals';

describe('stats-totals', () => {
  it('returns null while either projection is absent', () => {
    expect(totalsFromProjections(undefined, undefined)).toBeNull();
    expect(totalsFromProjections({ turns: 1, steps: 1, llmMs: 1, toolMs: 1, ttftSteps: 0, ttftMs: 0, decodeMs: 0, decodeTokens: 0 }, undefined)).toBeNull();
    expect(totalsFromProjections(undefined, { uncachedInputTokens: 0, cacheReadTokens: 0, cacheWriteTokens: 0, outputTokens: 0 })).toBeNull();
  });

  it('maps a measured session projection', () => {
    const totals = totalsFromProjections(
      { turns: 4, steps: 9, llmMs: 12_000, toolMs: 3_000, ttftSteps: 9, ttftMs: 900, decodeMs: 10_000, decodeTokens: 500 },
      { uncachedInputTokens: 10_000, cacheReadTokens: 30_000, cacheWriteTokens: 5_000, outputTokens: 2_000 },
    );
    expect(totals).toMatchObject({
      turnCount: 4, stepCount: 9, context: 45_000, output: 2_000, cacheRead: 30_000,
      cacheWrite: 5_000, cacheContext: 45_000, ttft: 900, model: 12_000, tool: 3_000, toolWall: 3_000, wall: 15_000,
    });
    expect(totals!.cacheHit).toBeCloseTo(30_000 / 45_000);
    expect(totals!.tps).toBe(50);
  });

  it('leaves an empty session unmeasured rather than zero', () => {
    const totals = totalsFromProjections(
      { turns: 0, steps: 0, llmMs: 0, toolMs: 0, ttftSteps: 0, ttftMs: 0, decodeMs: 0, decodeTokens: 0 },
      { uncachedInputTokens: 0, cacheReadTokens: 0, cacheWriteTokens: 0, outputTokens: 0 },
    );
    expect(totals).toMatchObject({
      turnCount: 0, stepCount: 0, context: null, output: null, cacheHit: null, ttft: null,
      model: null, tps: null, tool: null, toolWall: null, wall: null,
    });
  });
});