import { describe, expect, it } from 'vitest';
import {
  CALL_LIMIT, callArguments, clip, countLines, editDelta, fallbackState, foldEvent, isCodeMode,
  newState, promptOf, stepMetrics, toolSpanUnion, triggerSenderOf,
  type StatsSessionEvent,
} from './stats-fold';
import type { StatsCall, StatsStepState } from './stats-contract';

/** Build a call record with every required field defaulted. */
function call(overrides: Partial<StatsCall> & { callId: string; seq: number }): StatsCall {
  return {
    name: 'read',
    hint: null,
    chars: null,
    lines: null,
    error: false,
    added: null,
    removed: null,
    before: null,
    after: null,
    args: null,
    inner: false,
    text: null,
    truncated: false,
    ms: null,
    startedAt: null,
    endedAt: null,
    ...overrides,
  };
}

describe('stats-fold', () => {
  it('counts lines like the harness, including a trailing newline', () => {
    expect(countLines('')).toBe(0);
    expect(countLines('a')).toBe(1);
    expect(countLines('a\n')).toBe(1);
    expect(countLines('a\nb')).toBe(2);
    expect(countLines('a\nb\n')).toBe(2);
    expect(countLines('\n')).toBe(1);
  });

  it('clips text to one line and bounds its length', () => {
    expect(clip(undefined, 10)).toBeNull();
    expect(clip('   ', 10)).toBeNull();
    expect(clip('  a   b  ', 10)).toBe('a b');
    expect(clip('abcdef', 4)).toBe('abc…');
    expect(clip('abcd', 4)).toBe('abcd');
  });

  it('recognizes the Code-Mode runner and nothing else', () => {
    expect(isCodeMode('run_code')).toBe(true);
    expect(isCodeMode('RunCode')).toBe(true);
    expect(isCodeMode('runCode')).toBe(true);
    expect(isCodeMode('code')).toBe(false);
    expect(isCodeMode('run-code')).toBe(false);
    expect(isCodeMode(null)).toBe(false);
  });

  it('derives edit line deltas and bounded before/after text', () => {
    expect(editDelta('read', {})).toBeNull();
    expect(editDelta('write', {})).toBeNull();
    expect(editDelta('write', { content: 'a\nb\n' })).toEqual({ added: 2, removed: 0, before: null, after: 'a\nb\n' });
    expect(editDelta('edit', { old_string: 'a\nb', new_string: 'a\nc' })).toEqual({
      added: 1, removed: 1, before: 'a\nb', after: 'a\nc',
    });
    expect(editDelta('apply_patch', { old: 'x', new: 'x\ny' })).toEqual({ added: 1, removed: 0, before: 'x', after: 'x\ny' });
    expect(editDelta('edit', {})).toBeNull();
  });

  it('builds call arguments from structured or raw JSON', () => {
    const write = callArguments('write', { content: 'a\nb' });
    expect(write.added).toBe(2);
    expect(write.args).toBe('{"content":"a\\nb"}');
    const read = callArguments('read', '{"file_path":"C:\\\\w\\\\a\\\\b\\\\c.txt"}');
    expect(read.hint).toBe('b/c.txt');
    const broken = callArguments('grep', '{not json');
    expect(broken.hint).toBeNull();
    expect(broken.args).toBe('{not json');
  });

  it('folds a text step into timings, context, and a settled answer', () => {
    const events: StatsSessionEvent[] = [
      { type: 'step/start', seq: 1, time: 1_000, data: { turn: 2, step: 1 } },
      { type: 'assistant/live-chunk', seq: 2, time: 1_100, data: { turn: 2, step: 1, chunk: { type: 'text-delta', text: 'h' } } },
      { type: 'assistant/live-chunk', seq: 3, time: 1_200, data: { turn: 2, step: 1, chunk: { type: 'text-delta', text: 'i' } } },
      { type: 'assistant/live-chunk', seq: 4, time: 1_300, data: { turn: 2, step: 1, chunk: { type: 'usage', usage: { inputTokens: 100 } } } },
      {
        type: 'assistant/message', seq: 5, time: 1_500,
        data: {
          turn: 2, step: 1,
          message: { content: [{ type: 'text', text: 'Hello\nworld' }] },
          usage: { inputTokens: 100, cacheReadTokens: 900, cacheWriteTokens: 0, outputTokens: 50 },
        },
      },
      { type: 'step/end', seq: 6, time: 1_600, data: { turn: 2, step: 1 } },
    ];
    let state: StatsStepState | undefined;
    for (const event of events) state = foldEvent(state, event);
    expect(state).toBeDefined();
    const metrics = stepMetrics(state!);
    expect(metrics).toMatchObject({
      turn: 2, step: 1, startTime: 1_000, endTime: 1_600,
      context: 1_000, output: 50, ttft: 100, model: 500, decode: 400, wall: 600,
      running: false, aborted: false, interrupted: false,
    });
    expect(metrics.tps).toBeCloseTo(125);
    expect(metrics.cacheRead).toBe(900);
    expect(metrics.cacheHit).toBe(0.9);
    expect(metrics.answer).toBe('Hello\nworld');
    expect(metrics.answerBody).toBe('Hello\nworld');
  });

  it('uses the stream first-token clock on an attempt', () => {
    let state = foldEvent(undefined, { type: 'step/start', seq: 1, time: 1_000, data: { turn: 1, step: 1 } });
    state = foldEvent(state, { type: 'assistant/live-chunk', seq: 2, time: 1_400, data: { turn: 1, step: 1, chunk: { type: 'usage', usage: { outputTokens: 5 } } } });
    expect(state?.firstTokenTime).toBeNull();
    state = foldEvent(state, { type: 'assistant/attempt', seq: 3, time: 1_450, data: { turn: 1, step: 1, stream: { firstTokenTime: 1_250 } } });
    expect(state?.firstTokenTime).toBe(1_250);
    // An attempt without a useable stream clock leaves the value unrecorded.
    const noClock = foldEvent(undefined, { type: 'assistant/attempt', seq: 1, time: 10, data: { turn: 1, step: 1, stream: {} } });
    expect(noClock?.firstTokenTime).toBeNull();
  });

  it('pairs tool calls with results and tracks failures and missing starts', () => {
    let state = foldEvent(undefined, { type: 'step/start', seq: 1, time: 1_000, data: { turn: 1, step: 1 } });
    state = foldEvent(state, {
      type: 'tool/call', seq: 2, time: 1_100,
      data: { turn: 1, step: 1, callId: 'c1', name: 'read', arguments: { file_path: 'C:\\a\\b\\c.txt' } },
    });
    state = foldEvent(state, {
      type: 'tool/call', seq: 3, time: 1_150,
      data: { turn: 1, step: 1, callId: 'c1', name: 'read', arguments: {} },
    });
    expect(state?.toolOpen).toBe(1);
    expect(state?.tools).toEqual({ read: 2 });
    state = foldEvent(state, {
      type: 'tool/result', seq: 4, time: 1_300,
      data: { turn: 1, step: 1, message: { content: [{ type: 'text', text: '123\n45' }], source: { callId: 'c1' } } },
    });
    expect(state?.toolPairs).toBe(1);
    expect(state?.toolMs).toBe(150);
    expect(state?.toolOpen).toBe(0);
    expect(state?.calls?.c1).toMatchObject({ chars: 6, lines: 2, ms: 200, endedAt: 1_300, error: false });
    state = foldEvent(state, {
      type: 'tool/result', seq: 5, time: 1_400,
      data: { turn: 1, step: 1, message: { content: [], source: { callId: 'missing' } } },
    });
    expect(state?.toolMissing).toBe(1);
    state = foldEvent(state, {
      type: 'tool/call', seq: 6, time: 1_500,
      data: { turn: 1, step: 1, callId: 'c2', name: 'terminal', arguments: { command: 'false' } },
    });
    state = foldEvent(state, {
      type: 'tool/result', seq: 7, time: 1_600,
      data: { turn: 1, step: 1, message: { content: [{ type: 'text', text: 'boom' }], source: { callId: 'c2' }, isError: true } },
    });
    expect(state?.toolErrors).toBe(1);
    expect(state?.calls?.c2?.error).toBe(true);
    state = foldEvent(state, { type: 'ppl/retry', seq: 8, time: 1_700, data: { turn: 1, step: 1 } } as unknown as StatsSessionEvent);
    expect(state?.retries).toBe(0);
    state = foldEvent(state, { type: 'llm/retry', seq: 8, time: 1_700, data: { turn: 1, step: 1 } });
    expect(state?.retries).toBe(1);
    state = foldEvent(state, { type: 'step/end', seq: 9, time: 1_800, data: { turn: 1, step: 1 } });
    const metrics = stepMetrics(state!);
    expect(metrics.tool).toBe(250);
    expect(metrics.toolWall).toBe(300);
    expect(metrics.toolErrors).toBe(1);
    expect(metrics.toolPending).toBe(1);
    expect(metrics.toolOutput).toBe(10);
    expect(metrics.running).toBe(false);
    expect(metrics.aborted).toBe(true);
  });

  it('folds Code-Mode inner dispatches without a start clock', () => {
    let state = foldEvent(undefined, { type: 'step/start', seq: 1, time: 1_000, data: { turn: 1, step: 1 } });
    state = foldEvent(state, { type: 'tool/ptc-dispatch-start', seq: 2, time: 1_200, data: { subCallId: 's1', rootCallId: 'r1' } });
    state = foldEvent(state, {
      type: 'tool/ptc-dispatch', seq: 3, time: 1_500,
      data: { subCallId: 's1', name: 'grep', arguments: { pattern: 'x' }, content: [{ type: 'text', text: 'abc' }], isError: false },
    });
    expect(state?.calls?.s1).toMatchObject({ inner: true, ms: 300, chars: 3, endedAt: 1_500 });
    expect(state?.tools).toEqual({ grep: 1 });
    // A dispatch with no recorded start keeps its duration unrecorded.
    state = foldEvent(state, {
      type: 'tool/ptc-dispatch', seq: 4, time: 1_600,
      data: { subCallId: 's2', name: 'grep', content: [{ type: 'text', text: 'x' }], isError: true },
    });
    expect(state?.calls?.s2?.ms).toBeNull();
    expect(state?.toolErrors).toBe(1);
    expect(foldEvent(undefined, { type: 'tool/ptc-dispatch', seq: 1, time: 1, data: { subCallId: 's', name: 'read', content: [], isError: false } })).toBeUndefined();
    expect(foldEvent(undefined, { type: 'tool/ptc-dispatch-start', seq: 1, time: 1, data: { subCallId: 's', rootCallId: 'r' } })).toBeUndefined();
  });

  it('merges tool spans that overlap and sums disjoint ones', () => {
    const overlapped = toolSpanUnion([
      call({ callId: 'a', seq: 1, startedAt: 1_000, endedAt: 1_300 }),
      call({ callId: 'b', seq: 2, startedAt: 1_100, endedAt: 1_500 }),
    ]);
    expect(overlapped).toBe(500);
    const disjoint = toolSpanUnion([
      call({ callId: 'a', seq: 1, startedAt: 1_000, endedAt: 1_100 }),
      call({ callId: 'b', seq: 2, startedAt: 1_200, endedAt: 1_500 }),
      call({ callId: 'c', seq: 3, startedAt: 1_400, endedAt: 1_600 }),
    ]);
    expect(disjoint).toBe(500);
    expect(toolSpanUnion([call({ callId: 'a', seq: 1 })])).toBeNull();
    expect(toolSpanUnion([])).toBeNull();
  });

  it('caps the listed calls per step', () => {
    let state = foldEvent(undefined, { type: 'step/start', seq: 1, time: 1_000, data: { turn: 1, step: 1 } });
    for (let index = 0; index < CALL_LIMIT + 3; index += 1) {
      state = foldEvent(state, {
        type: 'tool/call', seq: 2 + index, time: 1_100 + index,
        data: { turn: 1, step: 1, callId: `c${index}`, name: 'read', arguments: {} },
      });
    }
    const metrics = stepMetrics(state!);
    expect(metrics.calls).toHaveLength(CALL_LIMIT);
    expect(metrics.tools).toEqual([{ name: 'read', count: CALL_LIMIT + 3 }]);
  });

  it('classifies trigger senders and extracts prompt text and images', () => {
    expect(triggerSenderOf({
      content: [{ type: 'text', text: 'Team message from Alice: hi' }],
      source: { kind: 'team-message' },
    })).toBe('Alice');
    expect(triggerSenderOf({
      content: [{ type: 'text', text: 'Agent 8f0c6a2e-1111-2222-3333-444455556666 sent a message: hi' }],
      source: { kind: 'agent-message' },
    })).toBeNull();
    expect(triggerSenderOf({ content: [{ type: 'text', text: 'Agent bob sent a message: hi' }], source: { kind: 'agent-message' } })).toBe('bob');
    expect(triggerSenderOf({ content: [], source: { kind: 'user' } })).toBeNull();

    const prompt = promptOf({
      content: [
        { type: 'text', text: '  look at  this ' },
        { type: 'image', attachment: { attachmentId: 'img-1', name: 'shot.png' } },
        { type: 'text', text: 'now' },
      ],
      source: { kind: 'user' },
    });
    expect(prompt.text).toBe('look at this now');
    expect(prompt.images).toEqual([{ attachmentId: 'img-1', name: 'shot.png' }]);
  });

  it('rebuilds state from surviving matches', () => {
    const state = fallbackState([
      { event: { type: 'step/start', seq: 1, time: 100, data: { turn: 1, step: 1 } } },
      { event: { type: 'step/end', seq: 2, time: 300, data: { turn: 1, step: 1 } } },
    ]);
    expect(state).toMatchObject({ turn: 1, step: 1, startTime: 100, endTime: 300, ended: true });
    expect(fallbackState([])).toBeUndefined();
  });

  it('starts a state from a mid-step event when the window lost step/start', () => {
    const state = foldEvent(undefined, {
      type: 'assistant/message', seq: 5, time: 900,
      data: { turn: 4, step: 2, message: { content: [{ type: 'text', text: 'partial' }] }, usage: { outputTokens: 3 } },
    });
    const metrics = stepMetrics(state!);
    expect(metrics).toMatchObject({ turn: 4, step: 2, startTime: null, ttft: null, model: null, output: 3 });
    expect(newState(1, 1).provider).toBeNull();
  });
});