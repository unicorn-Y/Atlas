import { describe, expect, it } from 'vitest';
import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentEvent } from '../../../types/runtime';
import type { Step } from '../timeline';
import { projectStats } from './stats-projection';
import { aggregateModelUsage } from './stats-aggregate';

/** One transcript message with the wire defaults the projection expects. */
function message(id: string, role: string, content: string, createdAt?: string): ConversationMessage {
  return { id, conversation_id: 'conv-1', role, content, ...(createdAt === undefined ? {} : { created_at: createdAt }) };
}

/** One timeline step with every required field defaulted to a finished tool call. */
function step(overrides: Partial<Step> & { id: string; toolName: string; startedAt: string }): Step {
  return {
    category: 'file-read',
    verb: '读取',
    state: 'done',
    output: '',
    ...overrides,
  };
}

/** One runtime event with the AgentEvent envelope defaults. */
function event(type: AgentEvent['type'], timestamp: string, data: Record<string, unknown>, id = `${type}-1`): AgentEvent {
  return { id, runId: 'run-1', sequence: 1, type, timestamp, data };
}

describe('stats-projection', () => {
  it('projects an empty transcript to an empty snapshot', () => {
    expect(projectStats({ messages: [], steps: [] })).toEqual({ turns: [], stepCount: 0 });
  });

  it('keeps answer-only turns with unknown token metrics', () => {
    const snapshot = projectStats({
      messages: [
        message('m1', 'user', 'hello', '2026-01-01T00:00:01Z'),
        message('m2', 'assistant', 'Hi there', '2026-01-01T00:00:02Z'),
        message('m3', 'user', 'second', '2026-01-01T00:00:03Z'),
        message('m4', 'assistant', 'Done', '2026-01-01T00:00:04Z'),
      ],
      steps: [],
    });
    expect(snapshot.turns).toHaveLength(2);
    expect(snapshot.stepCount).toBe(2);
    const first = snapshot.turns[0]!;
    expect(first.prompt).toBe('hello');
    expect(first.answer).toBe('Hi there');
    expect(first.context).toBeNull();
    expect(first.output).toBeNull();
    expect(first.steps).toHaveLength(1);
    expect(first.steps[0]!.answer).toBe('Hi there');
    expect(first.steps[0]!.startTime).toBeNull();
    expect(snapshot.turns[1]!.prompt).toBe('second');
    expect(snapshot.turns[1]!.answer).toBe('Done');
  });

  it('merges tool steps and recorded usage into one turn', () => {
    const snapshot = projectStats({
      messages: [
        message('m1', 'user', 'do it', '2026-01-01T00:00:00Z'),
        message('m2', 'assistant', 'done', '2026-01-01T00:00:04Z'),
      ],
      steps: [
        step({
          id: 't1',
          toolName: 'read_file',
          startedAt: '2026-01-01T00:00:01Z',
          endedAt: '2026-01-01T00:00:02.500Z',
          target: 'src/a.ts',
          result: 'abc\ndef',
        }),
      ],
      events: [
        event('run.usage', '2026-01-01T00:00:03Z', {
          input_tokens: 1_000,
          cached_input_tokens: 800,
          output_tokens: 50,
          duration_ms: 2_000,
          first_token_ms: 500,
          model: 'deepseek-v4',
          provider: 'deepseek',
        }),
      ],
    });
    expect(snapshot.turns).toHaveLength(1);
    const turn = snapshot.turns[0]!;
    expect(turn.steps).toHaveLength(2);
    expect(turn.prompt).toBe('do it');
    expect(turn.answer).toBe('done');
    expect(turn.context).toBe(1_000);
    expect(turn.output).toBe(50);
    expect(turn.cacheRead).toBe(800);
    expect(turn.cacheHit).toBeCloseTo(0.8);
    expect(turn.ttft).toBe(500);
    expect(turn.model).toBe(2_000);
    expect(turn.decode).toBe(1_500);
    expect(turn.tps).toBeCloseTo(50 / 1.5);
    expect(turn.tools).toEqual([{ name: 'read_file', count: 1 }]);
    const toolRow = turn.steps[0]!;
    expect(toolRow.tools).toEqual([{ name: 'read_file', count: 1 }]);
    expect(toolRow.tool).toBe(1_500);
    expect(toolRow.calls[0]).toMatchObject({ name: 'read_file', chars: 7, lines: 2, hint: 'src/a.ts' });
    const usageRow = turn.steps[1]!;
    expect(usageRow).toMatchObject({ provider: 'deepseek', modelId: 'deepseek-v4', context: 1_000, output: 50 });
    expect(turn.steps[1]!.answer).toBe('done');
    expect(aggregateModelUsage(snapshot.turns)).toEqual([
      { provider: 'deepseek', model: 'deepseek-v4', inputTokens: 200, outputTokens: 50, cacheReadTokens: 800, steps: 1 },
    ]);
  });

  it('leaves a partially reported usage measured and a missing model unknown', () => {
    const snapshot = projectStats({
      messages: [message('m1', 'user', 'go', '2026-01-01T00:00:00Z')],
      steps: [],
      events: [event('run.usage', '2026-01-01T00:00:01Z', { output_tokens: 12 })],
    });
    const turn = snapshot.turns[0]!;
    expect(turn.output).toBe(12);
    expect(turn.context).toBeNull();
    expect(turn.cacheRead).toBeNull();
    expect(turn.ttft).toBeNull();
    expect(turn.model).toBeNull();
    expect(turn.steps[0]!.modelId).toBeNull();
    expect(aggregateModelUsage(snapshot.turns)[0]).toMatchObject({ model: '未知模型', outputTokens: 12, steps: 1 });
  });

  it('passes large token counts through without rounding them away', () => {
    const snapshot = projectStats({
      messages: [message('m1', 'user', 'big', '2026-01-01T00:00:00Z')],
      steps: [],
      events: [event('run.usage', '2026-01-01T00:00:01Z', {
        input_tokens: 12_345_678, cached_input_tokens: 2_000_000, output_tokens: 9_876_543,
        model: 'big-model', provider: 'p',
      })],
    });
    expect(snapshot.turns[0]!.context).toBe(12_345_678);
    expect(snapshot.turns[0]!.output).toBe(9_876_543);
    expect(snapshot.turns[0]!.cacheRead).toBe(2_000_000);
  });

  it('maps compaction reports to synthetic rows with the recorded token drop', () => {
    const snapshot = projectStats({
      messages: [
        message('m1', 'user', 'long session', '2026-01-01T00:00:00Z'),
        message('m2', 'assistant', 'ok', '2026-01-01T00:00:10Z'),
      ],
      steps: [],
      events: [
        event('run.compaction.progress', '2026-01-01T00:00:05Z', { before_tokens: 10_000, after_tokens: 4_000, duration_ms: 1_500 }),
      ],
    });
    const compaction = snapshot.turns[0]!.compactions[0]!;
    expect(compaction).toMatchObject({
      compactionId: 'compaction:run.compaction.progress-1',
      turn: 1,
      wall: 1_500,
      running: false,
      shadowedTokens: 6_000,
      provider: null,
      model: null,
      context: null,
    });
    expect(compaction.startTime).toBe(Date.parse('2026-01-01T00:00:05Z') - 1_500);
  });

  it('classifies steps into turns by their recorded start time', () => {
    const snapshot = projectStats({
      messages: [
        message('m1', 'user', 'first', '2026-01-01T00:00:00Z'),
        message('m2', 'assistant', 'one', '2026-01-01T00:00:05Z'),
        message('m3', 'user', 'second', '2026-01-01T00:00:10Z'),
        message('m4', 'assistant', 'two', '2026-01-01T00:00:20Z'),
      ],
      steps: [
        step({ id: 's1', toolName: 'read_file', startedAt: '2026-01-01T00:00:02Z', endedAt: '2026-01-01T00:00:03Z' }),
        step({ id: 's2', toolName: 'terminal', startedAt: '2026-01-01T00:00:12Z', endedAt: '2026-01-01T00:00:13Z' }),
      ],
    });
    expect(snapshot.turns.map(turn => turn.tools.map(item => item.name))).toEqual([['read_file'], ['terminal']]);
  });

  it('keeps steps when the transcript has no messages', () => {
    const snapshot = projectStats({
      messages: [],
      steps: [step({ id: 's1', toolName: 'terminal', startedAt: '2026-01-01T00:00:01Z', endedAt: '2026-01-01T00:00:02Z' })],
    });
    expect(snapshot.turns).toHaveLength(1);
    expect(snapshot.turns[0]!.prompt).toBeNull();
    expect(snapshot.turns[0]!.steps).toHaveLength(1);
  });

  it('marks a running step as pending instead of inventing a duration', () => {
    const snapshot = projectStats({
      messages: [message('m1', 'user', 'run', '2026-01-01T00:00:00Z')],
      steps: [step({ id: 's1', toolName: 'terminal', startedAt: '2026-01-01T00:00:01Z', state: 'running' })],
    });
    const row = snapshot.turns[0]!.steps[0]!;
    expect(row.running).toBe(true);
    expect(row.wall).toBeNull();
    expect(row.tool).toBeNull();
    expect(row.toolPending).toBe(1);
  });

  it('marks a cancelled step as aborted without an error', () => {
    const snapshot = projectStats({
      messages: [message('m1', 'user', 'stop', '2026-01-01T00:00:00Z')],
      steps: [step({ id: 's1', toolName: 'terminal', startedAt: '2026-01-01T00:00:01Z', endedAt: '2026-01-01T00:00:02Z', state: 'cancelled' })],
    });
    const row = snapshot.turns[0]!.steps[0]!;
    expect(row.aborted).toBe(true);
    expect(row.toolErrors).toBe(0);
    expect(row.running).toBe(false);
  });
});