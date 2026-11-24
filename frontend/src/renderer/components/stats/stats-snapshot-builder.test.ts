import { describe, expect, it } from 'vitest';
import { EMPTY_STATS_SNAPSHOT, StatsSnapshotBuilder, buildStatsSnapshot } from './stats-snapshot-builder';
import type { StatsStepMetrics, StatsViewNode } from './stats-contract';

/** Minimal step metrics for node fixtures. */
function stepMetrics(turn: number, step: number): StatsStepMetrics {
  return {
    turn, step, startTime: 1_000, endTime: 2_000, context: null, ttft: null, model: null, decode: null,
    tps: null, output: null, tool: null, toolWall: null, tools: [], calls: [], toolOutput: null,
    retries: 0, toolErrors: 0, answer: null, answerBody: null, answerTruncated: false,
    cacheRead: null, cacheWrite: null, cacheHit: null, wall: 1_000, toolPending: 0,
    running: false, interrupted: false, aborted: false, provider: null, modelId: null,
  };
}

/** One step node. */
function node(turn: number, step: number): StatsViewNode {
  return {
    key: `step:${turn}:${step}`,
    kind: 'stats-step',
    id: `${turn}:${step}`,
    target: 'stats',
    anchorSeq: step,
    location: { kind: 'step', turn: { turn }, step: { step } },
    data: { kind: 'step', metrics: stepMetrics(turn, step) },
  };
}

describe('stats-snapshot-builder', () => {
  it('exposes a stable empty snapshot', () => {
    expect(EMPTY_STATS_SNAPSHOT).toEqual({ turns: [], stepCount: 0 });
  });

  it('builds turns and counts steps from a node set', () => {
    const snapshot = buildStatsSnapshot([node(1, 1), node(1, 2), node(2, 1)]);
    expect(snapshot.stepCount).toBe(3);
    expect(snapshot.turns.map(turn => turn.turn)).toEqual([1, 2]);
  });

  it('replaces and applies incremental upserts', () => {
    const builder = new StatsSnapshotBuilder();
    expect(builder.empty).toEqual(EMPTY_STATS_SNAPSHOT);
    expect(builder.replace({ nodes: [node(1, 1)] }).stepCount).toBe(1);
    const same = builder.apply({ upserts: [] });
    expect(same.stepCount).toBe(1);
    const applied = builder.apply({ upserts: [node(1, 2)] });
    expect(applied.stepCount).toBe(2);
    // Re-upserting the same node key replaces it instead of duplicating.
    const replaced = builder.apply({ upserts: [node(1, 2)] });
    expect(replaced.stepCount).toBe(2);
    const cleared = builder.replace({ nodes: [] });
    expect(cleared).toEqual({ turns: [], stepCount: 0 });
  });
});