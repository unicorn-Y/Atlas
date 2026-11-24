import { describe, expect, it } from 'vitest';
import { eventMetrics, locationTurnStep, type StatsEventInput } from './stats-event';

describe('stats-event', () => {
  it('resolves turn and step locations', () => {
    expect(locationTurnStep(undefined)).toBeNull();
    expect(locationTurnStep({ kind: 'unresolved' })).toBeNull();
    expect(locationTurnStep({ kind: 'turn', turn: { turn: 3 } })).toEqual({ turn: 3, step: null });
    expect(locationTurnStep({ kind: 'step', turn: { turn: 3 }, step: { step: 4 } })).toEqual({ turn: 3, step: 4 });
  });

  it('normalizes a request header including series and tool count', () => {
    const metrics = eventMetrics({
      type: 'request/header',
      time: 10,
      data: {
        reason: 'initial',
        startsSeries: true,
        header: { config: { provider: 'deepseek', model: 'v4' }, tools: [{}, {}, {}] },
      },
    }, { kind: 'turn', turn: { turn: 2 } });
    expect(metrics).toMatchObject({
      kind: 'request-header', turn: 2, step: null, time: 10, reason: 'initial', series: true,
      provider: 'deepseek', model: 'v4', toolCount: 3,
    });
  });

  it('classifies system-message surface operations', () => {
    const message = { content: [{ type: 'text', text: 'sys' }] };
    expect(eventMetrics({ type: 'system/message', time: 1, surfaceOp: 'append', data: { message } }, undefined))
      .toMatchObject({ kind: 'system-prompt', surfaceOp: 'append', chars: 3 });
    expect(eventMetrics({ type: 'system/message', time: 1, data: { message } }, undefined))
      .toMatchObject({ kind: 'system-prompt', surfaceOp: 'replace', chars: 3 });
    expect(eventMetrics({ type: 'system/message', time: 1, data: { message: { content: [] } } }, undefined))
      .toMatchObject({ kind: 'system-prompt', surfaceOp: 'clear', chars: 0 });
  });

  it('normalizes tool-set changes only from the tool registry', () => {
    const content = [
      { type: 'tool-addition', toolName: 'read_file' },
      { type: 'tool-removal', toolName: 'terminal' },
    ];
    expect(eventMetrics({
      type: 'developer/message', time: 2,
      data: { message: { content, source: { kind: 'tool-registry' } } },
    }, undefined)).toMatchObject({ kind: 'tool-set', added: ['read_file'], removed: ['terminal'], chars: null });
    expect(eventMetrics({
      type: 'developer/message', time: 2,
      data: { message: { content, source: { kind: 'user' } } },
    }, undefined)).toBeNull();
    expect(eventMetrics({
      type: 'developer/message', time: 2,
      data: { message: { content: [], source: { kind: 'tool-registry' } } },
    }, undefined)).toBeNull();
  });

  it('normalizes context prunes, request context, and retries', () => {
    expect(eventMetrics({ type: 'compaction/prune', time: 3, data: { shadowedTokenCount: 4_000 } }, undefined))
      .toMatchObject({ kind: 'context-prune', shadowedTokens: 4_000 });
    expect(eventMetrics({
      type: 'request/context', time: 4,
      data: { provider: 'p', model: 'm', systemPromptUpdate: 'replace', contextWindow: 128_000 },
    }, { kind: 'step', turn: { turn: 1 }, step: { step: 2 } })).toMatchObject({
      kind: 'request-context', turn: 1, step: 2, provider: 'p', model: 'm', status: 'replace', chars: 128_000,
    });
    expect(eventMetrics({
      type: 'llm/retry', time: 5,
      data: { turn: 3, step: 4, provider: 'p', mode: 'backoff', retry: 2, delayMs: 1_500, failure: { message: 'rate limited' } },
    }, undefined)).toMatchObject({
      kind: 'model-retry', turn: 3, step: 4, status: 'backoff', retry: 2, delayMs: 1_500, error: 'rate limited',
    });
    expect(eventMetrics({ type: 'assistant/attempt', time: 6, data: { turn: 1, step: 1 } }, undefined))
      .toMatchObject({ kind: 'model-attempt', status: 'attempt' });
  });

  it('keeps runtime/time context messages as refresh rows and ignores human prompts', () => {
    expect(eventMetrics({
      type: 'user/message', time: 7,
      data: { content: [{ type: 'text', text: 'clock' }], source: { kind: 'time-context' } },
    }, { kind: 'turn', turn: { turn: 1 } })).toMatchObject({ kind: 'context-refresh', status: 'time-context', chars: 5 });
    expect(eventMetrics({
      type: 'user/message', time: 7,
      data: { content: [{ type: 'text', text: 'hello' }], source: { kind: 'user' } },
    }, undefined)).toBeNull();
  });

  it('normalizes approval asks and decisions', () => {
    expect(eventMetrics({
      type: 'approval/asked', time: 8, data: { toolName: 'terminal', reason: 'needs write access' },
    }, undefined)).toMatchObject({ kind: 'approval', status: 'asked', label: 'terminal', error: 'needs write access' });
    expect(eventMetrics({
      type: 'approval/decided', time: 9, data: { outcome: 'allowed-once' },
    }, undefined)).toMatchObject({ kind: 'approval', status: 'allowed-once' });
  });

  it('returns null for events the table does not explain', () => {
    expect(eventMetrics({ type: 'step/start', time: 1, data: {} } as unknown as StatsEventInput, undefined)).toBeNull();
  });
});