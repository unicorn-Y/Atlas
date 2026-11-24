/** Snapshot builder turning published nodes into turn rows. */

import { buildTurns } from './stats-aggregate';
import type { StatsSnapshot, StatsViewNode } from './stats-contract';

const EMPTY_LIST: readonly never[] = [];

/** Stable snapshot used before a Session assembled any performance node. */
export const EMPTY_STATS_SNAPSHOT: StatsSnapshot = { turns: EMPTY_LIST, stepCount: 0 };

/** Build the published snapshot from one full node set. */
export function buildStatsSnapshot(nodes: Iterable<StatsViewNode>): StatsSnapshot {
  const turns = buildTurns(nodes);
  return {
    turns,
    stepCount: turns.reduce((sum, turn) => sum + turn.steps.length, 0),
  };
}

/** Incremental builder over the target's materialized nodes. */
export class StatsSnapshotBuilder {
  private readonly nodes = new Map<string, StatsViewNode>();
  private current: StatsSnapshot = EMPTY_STATS_SNAPSHOT;
  readonly empty: StatsSnapshot = EMPTY_STATS_SNAPSHOT;

  replace(input: { readonly nodes: readonly StatsViewNode[] }): StatsSnapshot {
    this.nodes.clear();
    for (const node of input.nodes) this.nodes.set(node.key, node);
    return this.snapshot();
  }

  apply(input: { readonly upserts: readonly StatsViewNode[] }): StatsSnapshot {
    if (input.upserts.length === 0) return this.current;
    for (const node of input.upserts) this.nodes.set(node.key, node);
    return this.snapshot();
  }

  private snapshot(): StatsSnapshot {
    this.current = buildStatsSnapshot(this.nodes.values());
    return this.current;
  }
}