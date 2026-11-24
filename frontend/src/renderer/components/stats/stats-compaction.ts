/** Compaction transaction state and its presentation as a synthetic step row. */

import type { StatsCompactionMetrics, StatsCompactionState, StatsUsage } from './stats-contract';
import {
  cacheHitRate, cacheReadTokens, cacheWriteTokens, contextTokens, isNumber, outputTokens,
} from './stats-usage';

/** One text block of a compaction summary. */
export interface StatsCompactionTextBlock {
  readonly type: string;
  readonly text?: string;
}

/** Event shape the compaction fold reads; only the members it uses are typed. */
export interface StatsCompactionEvent {
  readonly type: string;
  readonly seq: number;
  readonly time: number;
  readonly data: {
    readonly compactionId?: unknown;
    readonly turn?: number | null;
    readonly provider?: string | null;
    readonly model?: string | null;
    readonly usage?: StatsUsage | null;
    readonly shadowedTokenCount?: number | null;
    readonly summary?: readonly StatsCompactionTextBlock[];
    readonly error?: string | null;
  };
}

/**
 * Compaction id an event names.
 * @param event - event seen by the compaction fold.
 * @returns the nonempty compaction id, or null for events outside a transaction.
 */
export function compactionEventId(event: StatsCompactionEvent): string | null {
  if (event.type !== 'compaction/start'
    && event.type !== 'compaction/summary'
    && event.type !== 'compaction/end') return null;
  const value: unknown = event.data.compactionId;
  return typeof value === 'string' && value !== '' ? value : null;
}

/** Text characters of a content-block list, for the summary size note. */
function textChars(blocks: readonly { readonly type: string; readonly text?: string }[]): number {
  let chars = 0;
  for (const block of blocks) {
    if (block.type === 'text' && typeof block.text === 'string') chars += block.text.length;
  }
  return chars;
}

/**
 * Start state for one `compaction/start`.
 * @param event - the start event.
 * @returns state that later summary and end events refine.
 */
export function newCompactionState(event: StatsCompactionEvent): StatsCompactionState {
  if (event.type !== 'compaction/start') {
    throw new Error('stats-compaction start requires compaction/start');
  }
  const compactionId = typeof event.data.compactionId === 'string' ? event.data.compactionId : '';
  return {
    compactionId,
    turn: event.data.turn ?? null,
    startSeq: event.seq,
    startTime: event.time,
    summarySeq: null,
    endSeq: null,
    endTime: null,
    error: null,
    provider: null,
    model: null,
    usage: null,
    shadowedTokens: null,
    summaryChars: null,
    checkpointSeq: null,
  };
}

/**
 * Fold the summary or end of a compaction into its state.
 * @param state - state opened by compaction/start.
 * @param event - a matching compaction event.
 * @returns state after the event, or the same state for unrelated events.
 */
export function foldCompaction(state: StatsCompactionState, event: StatsCompactionEvent): StatsCompactionState {
  if (event.type === 'compaction/summary') {
    return {
      ...state,
      summarySeq: event.seq,
      provider: event.data.provider ?? null,
      model: event.data.model ?? null,
      usage: event.data.usage ?? null,
      shadowedTokens: event.data.shadowedTokenCount ?? null,
      summaryChars: textChars(event.data.summary ?? []),
    };
  }
  if (event.type === 'compaction/end') {
    return {
      ...state,
      turn: state.turn ?? event.data.turn ?? null,
      endSeq: event.seq,
      endTime: event.time,
      error: event.data.error ?? null,
    };
  }
  return state;
}

/**
 * View metrics of one compaction transaction.
 * @param state - folded compaction state.
 * @returns the row values; unavailable measurements stay null.
 */
export function compactionMetrics(state: StatsCompactionState): StatsCompactionMetrics {
  const usage = state.usage;
  const endTime = state.endTime;
  return {
    compactionId: state.compactionId,
    turn: state.turn,
    startTime: state.startTime,
    endTime,
    wall: isNumber(endTime) ? Math.max(0, endTime - state.startTime) : null,
    running: state.endSeq === null,
    context: contextTokens(usage),
    output: outputTokens(usage),
    cacheHit: cacheHitRate(usage),
    cacheRead: cacheReadTokens(usage),
    cacheWrite: cacheWriteTokens(usage),
    provider: state.provider,
    model: state.model,
    shadowedTokens: state.shadowedTokens,
    summaryChars: state.summaryChars,
    error: state.error,
  };
}