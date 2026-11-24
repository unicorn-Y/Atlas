import { describe, expect, it } from 'vitest';
import {
  aggregateModelUsage, aggregateTotals, aggregateTurn, buildTurns, turnContext,
} from './stats-aggregate';
import type { StatsCall, StatsStepMetrics, StatsViewNode } from './stats-contract';

/** Build a step row with every required field defaulted to "unrecorded". */
export function makeStep(overrides: Partial<StatsStepMetrics> = {}): StatsStepMetrics {
  return {
    turn: 1,
    step: 1,
    startTime: 1_000,
    endTime: 2_000,
    context: null,
    ttft: null,
    model: null,
    decode: null,
    tps: null,
    output: null,
    tool: null,
    toolWall: null,
    tools: [],
    calls: [],
    toolOutput: null,
    retries: 0,
    toolErrors: 0,
    answer: null,
    answerBody: null,
    answerTruncated: false,
    cacheRead: null,
    cacheWrite: null,
    cacheHit: null,
    wall: null,
    toolPending: 0,
    running: false,
    interrupted: false,
    aborted: false,
    provider: null,
    modelId: null,
    ...overrides,
  };
}

/** Build a call with every required field defaulted. */
function makeCall(overrides: Partial<StatsCall> & { callId: string; seq: number }): StatsCall {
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

/** One step node. */
function stepNode(turn: number, metrics: StatsStepMetrics, key = `step:${turn}:${metrics.step}`): StatsViewNode {
  return {
    key,
    kind: 'stats-step',
    id: `${turn}:${metrics.step}`,
    target: 'stats',
    anchorSeq: metrics.step,
    location: { kind: 'step', turn: { turn }, step: { step: metrics.step } },
    data: { kind: 'step', metrics },
  };
}

describe('stats-aggregate', () => {
  it('aggregates a turn with partial coverage as a lower bound', () => {
    const first = makeStep({
      step: 1,
      context: 1_000,
      output: 50,
      ttft: 100,
      model: 500,
      decode: 400,
      tool: 300,
      toolWall: 250,
      tools: [{ name: 'read', count: 2 }],
      toolOutput: 10,
      cacheRead: 900,
      cacheWrite: 0,
      cacheHit: 0.9,
      answer: 'first',
      wall: 900,
    });
    const second = makeStep({
      step: 2,
      startTime: 1_500,
      endTime: 2_600,
      model: 700,
      tools: [{ name: 'grep', count: 1 }],
      toolPending: 2,
      answer: 'last',
      wall: 1_100,
    });
    const turn = aggregateTurn(7, [first, second]);
    expect(turn.turn).toBe(7);
    expect(turn.context).toBe(1_000);
    expect(turn.ttft).toBe(100);
    expect(turn.ttftPending).toBe(1);
    expect(turn.model).toBe(1_200);
    expect(turn.modelPending).toBe(0);
    expect(turn.output).toBe(50);
    expect(turn.tool).toBe(300);
    expect(turn.toolPending).toBe(2);
    expect(turn.toolWall).toBe(250);
    expect(turn.tools).toEqual([{ name: 'read', count: 2 }, { name: 'grep', count: 1 }]);
    expect(turn.cacheHit).toBe(0.9);
    expect(turn.cacheRead).toBe(900);
    expect(turn.cacheContext).toBe(1_000);
    expect(turn.wall).toBe(1_600);
    expect(turn.lastStepWall).toBe(1_100);
    expect(turn.answer).toBe('last');
    expect(turn.running).toBe(false);
    expect(turn.toolErrors).toBe(0);
  });

  it('leaves fully unmeasured turn metrics null instead of zero', () => {
    const turn = aggregateTurn(1, [makeStep({ step: 1 }), makeStep({ step: 2, startTime: null, endTime: null })]);
    expect(turn.ttft).toBeNull();
    expect(turn.model).toBeNull();
    expect(turn.output).toBeNull();
    expect(turn.tool).toBeNull();
    expect(turn.toolWall).toBeNull();
    expect(turn.cacheHit).toBeNull();
    expect(turn.wall).toBeNull();
    expect(turn.ttftPending).toBe(0);
  });

  it('computes latest and cumulative context bases', () => {
    const turn = aggregateTurn(1, [
      makeStep({ step: 1, context: 100 }),
      makeStep({ step: 2, context: 250 }),
      makeStep({ step: 3, context: null }),
    ]);
    expect(turnContext(turn, 'latest')).toBe(250);
    expect(turnContext(turn, 'cumulative')).toBe(350);
    expect(turnContext(aggregateTurn(1, [makeStep()]), 'cumulative')).toBeNull();
  });

  it('aggregates totals across turns', () => {
    const one = aggregateTurn(1, [makeStep({
      context: 1_000, output: 50, ttft: 100, model: 500, decode: 400, tool: 300, toolWall: 250,
      cacheRead: 900, cacheWrite: 0, wall: 900,
    })]);
    const two = aggregateTurn(2, [makeStep({
      step: 1, context: 2_000, output: 80, ttft: 200, model: 700, decode: 500, tool: 400, toolWall: 350,
      cacheRead: 1_000, cacheWrite: 100, wall: 1_100,
    })]);
    const totals = aggregateTotals([one, two]);
    expect(totals).toMatchObject({
      turnCount: 2, stepCount: 2, context: 3_000, output: 130, ttft: 300, model: 1_200,
      tool: 700, toolWall: 600, cacheRead: 1_900, cacheWrite: 100, cacheContext: 3_000, wall: 2_000,
    });
    expect(totals.cacheHit).toBeCloseTo(1_900 / 3_000);
    expect(totals.tps).toBeCloseTo(130 / 0.9);
    expect(aggregateTotals([])).toMatchObject({
      turnCount: 0, stepCount: 0, context: null, output: null, cacheHit: null, tps: null, wall: null,
    });
  });

  it('groups nodes into turns, merges inner calls, and closes an interrupted tail', () => {
    const nodes: StatsViewNode[] = [
      {
        key: 'prompt:1', kind: 'stats-prompt', id: '1', target: 'stats', anchorSeq: 1,
        location: { kind: 'turn', turn: { turn: 1 } },
        data: { kind: 'prompt', turn: 1, prompt: 'hello', images: [], source: 'user', sender: null },
      },
      stepNode(1, makeStep({
        step: 1,
        endTime: null,
        running: true,
        calls: [makeCall({ callId: 'root', seq: 1, name: 'run_code', chars: 4 })],
        tools: [{ name: 'run_code', count: 1 }],
        toolOutput: 4,
      })),
      {
        key: 'inner:1:1', kind: 'stats-code-mode', id: 'code:r', target: 'stats', anchorSeq: 2,
        location: { kind: 'step', turn: { turn: 1 }, step: { step: 1 } },
        data: {
          kind: 'inner', turn: 1, step: 1,
          calls: [makeCall({ callId: 'inner', seq: 2, name: 'read', chars: 10, lines: 2, error: true })],
        },
      },
      {
        key: 'end:1', kind: 'stats-turn-end', id: '1:end', target: 'stats', anchorSeq: 3,
        location: { kind: 'turn', turn: { turn: 1 } },
        data: { kind: 'end', turn: 1, closeKind: 'interrupted', endTime: 2_500 },
      },
      {
        key: 'prompt:2', kind: 'stats-prompt', id: '2', target: 'stats', anchorSeq: 4,
        location: { kind: 'turn', turn: { turn: 2 } },
        data: { kind: 'prompt', turn: 2, prompt: 'again', images: [], source: 'user', sender: null },
      },
      stepNode(2, makeStep({ turn: 2, step: 1, startTime: 3_000, endTime: null, running: true })),
    ];
    const turns = buildTurns(nodes);
    expect(turns.map(turn => turn.turn)).toEqual([1, 2]);
    const first = turns[0]!;
    expect(first.prompt).toBe('hello');
    expect(first.steps).toHaveLength(1);
    expect(first.steps[0]).toMatchObject({ endTime: 2_500, wall: 1_500, running: false, aborted: true });
    expect(first.interrupted).toBe(true);
    // The runner call disappeared; the inner real tool took its place.
    expect(first.steps[0]!.calls.map(item => item.name)).toEqual(['read']);
    expect(first.steps[0]!.tools).toEqual([{ name: 'read', count: 1 }]);
    expect(first.steps[0]!.toolOutput).toBe(10);
    expect(first.steps[0]!.toolErrors).toBe(1);
    const second = turns[1]!;
    expect(second.prompt).toBe('again');
    expect(second.running).toBe(true);
  });

  it('drops a boundary-less step from a trimmed window', () => {
    // A late result naming an old turn with no start, prompt, or end is context, not a turn row.
    expect(buildTurns([stepNode(9, makeStep({ turn: 9, step: 1, startTime: null, endTime: null }))])).toEqual([]);
  });

  it('keeps the highest-priority prompt for a turn', () => {
    const nodes: StatsViewNode[] = [
      {
        key: 'p:context', kind: 'stats-prompt', id: 'c', target: 'stats', anchorSeq: 1,
        location: { kind: 'turn', turn: { turn: 1 } },
        data: { kind: 'prompt', turn: 1, prompt: 'runtime note', images: [], source: 'runtime-context', sender: null },
      },
      {
        key: 'p:user', kind: 'stats-prompt', id: 'u', target: 'stats', anchorSeq: 2,
        location: { kind: 'turn', turn: { turn: 1 } },
        data: { kind: 'prompt', turn: 1, prompt: 'typed question', images: [], source: 'user', sender: null },
      },
      stepNode(1, makeStep()),
    ];
    expect(buildTurns(nodes)[0]!.prompt).toBe('typed question');
  });

  it('aggregates token usage per model and skips unmeasured steps', () => {
    const turnOne = aggregateTurn(1, [
      makeStep({ step: 1, provider: 'deepseek', modelId: 'v3', context: 1_000, cacheRead: 900, output: 50 }),
      makeStep({ step: 2, provider: 'deepseek', modelId: 'v3', context: 500, cacheRead: 0, output: 25 }),
    ]);
    const turnTwo = aggregateTurn(2, [
      makeStep({ step: 1, provider: 'openai', modelId: 'gpt', context: null, output: null }),
      makeStep({ step: 2, provider: null, modelId: null }),
    ]);
    const usage = aggregateModelUsage([turnOne, turnTwo]);
    expect(usage).toHaveLength(2);
    expect(usage[0]).toMatchObject({ provider: 'deepseek', model: 'v3', outputTokens: 75, cacheReadTokens: 900, steps: 2 });
    expect(usage[0]!.inputTokens).toBe(600);
    expect(usage[1]).toMatchObject({ provider: 'openai', model: 'gpt', inputTokens: null, outputTokens: null, cacheReadTokens: null, steps: 1 });
  });
});