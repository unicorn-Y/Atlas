import { describe, expect, it } from 'vitest';
import {
  compactionEventId, compactionMetrics, foldCompaction, newCompactionState, type StatsCompactionEvent,
} from './stats-compaction';

const startEvent: StatsCompactionEvent = {
  type: 'compaction/start',
  seq: 10,
  time: 1_000,
  data: { compactionId: 'c-1', turn: 3 },
};

describe('stats-compaction', () => {
  it('accepts only matching events with a nonempty compaction id', () => {
    expect(compactionEventId(startEvent)).toBe('c-1');
    expect(compactionEventId({ type: 'compaction/summary', seq: 1, time: 0, data: { compactionId: 'x' } })).toBe('x');
    expect(compactionEventId({ type: 'compaction/end', seq: 1, time: 0, data: { compactionId: 'x' } })).toBe('x');
    expect(compactionEventId({ type: 'step/start', seq: 1, time: 0, data: { compactionId: 'x' } })).toBeNull();
    expect(compactionEventId({ type: 'compaction/start', seq: 1, time: 0, data: { compactionId: '' } })).toBeNull();
    expect(compactionEventId({ type: 'compaction/start', seq: 1, time: 0, data: { compactionId: 7 } })).toBeNull();
    expect(compactionEventId({ type: 'compaction/start', seq: 1, time: 0, data: {} })).toBeNull();
  });

  it('opens a state only for compaction/start', () => {
    const state = newCompactionState(startEvent);
    expect(state).toMatchObject({
      compactionId: 'c-1', turn: 3, startSeq: 10, startTime: 1_000,
      summarySeq: null, endSeq: null, summaryChars: null, shadowedTokens: null,
    });
    expect(() => newCompactionState({ ...startEvent, type: 'compaction/end' })).toThrow('compaction/start');
  });

  it('folds a summary with text-only character counting', () => {
    const state = foldCompaction(newCompactionState(startEvent), {
      type: 'compaction/summary',
      seq: 11,
      time: 1_200,
      data: {
        provider: 'deepseek',
        model: 'v4',
        usage: { inputTokens: 100, cacheReadTokens: 900, outputTokens: 25 },
        shadowedTokenCount: 50_000,
        summary: [{ type: 'text', text: 'abc' }, { type: 'tool', text: 'ignored' }, { type: 'text', text: 'de' }],
      },
    });
    expect(state.summarySeq).toBe(11);
    expect(state.provider).toBe('deepseek');
    expect(state.model).toBe('v4');
    expect(state.shadowedTokens).toBe(50_000);
    expect(state.summaryChars).toBe(5);

    const metrics = compactionMetrics(state);
    expect(metrics.running).toBe(true);
    expect(metrics.wall).toBeNull();
    expect(metrics.context).toBe(1_000);
    expect(metrics.output).toBe(25);
    expect(metrics.cacheHit).toBe(0.9);
    expect(metrics.cacheRead).toBe(900);
  });

  it('folds the end clock, error, and missing turn without inventing values', () => {
    const opened = newCompactionState({ ...startEvent, data: { compactionId: 'c-2', turn: null } });
    const ended = foldCompaction(opened, {
      type: 'compaction/end', seq: 12, time: 4_500, data: { turn: 8, error: 'summarizer failed' },
    });
    expect(ended.turn).toBe(8);
    expect(ended.endSeq).toBe(12);
    expect(ended.endTime).toBe(4_500);
    expect(ended.error).toBe('summarizer failed');
    expect(compactionMetrics(ended)).toMatchObject({ wall: 3_500, running: false, error: 'summarizer failed' });
  });

  it('keeps an already known turn when the end event carries none', () => {
    const opened = newCompactionState(startEvent);
    const ended = foldCompaction(opened, { type: 'compaction/end', seq: 12, time: 3_500, data: {} });
    expect(ended.turn).toBe(3);
    expect(ended.error).toBeNull();
  });

  it('returns the same state for unrelated events', () => {
    const opened = newCompactionState(startEvent);
    expect(foldCompaction(opened, { type: 'step/end', seq: 99, time: 9, data: {} })).toBe(opened);
  });

  it('clamps a negative wall to zero', () => {
    const state = foldCompaction(newCompactionState(startEvent), {
      type: 'compaction/end', seq: 2, time: 900, data: {},
    });
    expect(compactionMetrics(state).wall).toBe(0);
  });
});