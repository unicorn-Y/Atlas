import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { StatsTable, createViewState, defaultTurnOpen, isTimeRunning, totalSpan } from './StatsTable';
import type { StatsStepMetrics, StatsViewNode } from './stats-contract';
import { buildStatsSnapshot } from './stats-snapshot-builder';
import { aggregateTotals } from './stats-aggregate';

/** Minimal step metrics for table fixtures. */
function stepMetrics(overrides: Partial<StatsStepMetrics> = {}): StatsStepMetrics {
  return {
    turn: 1, step: 1, startTime: 1_000, endTime: 2_000, context: null, ttft: null, model: null, decode: null,
    tps: null, output: null, tool: null, toolWall: null, tools: [], calls: [], toolOutput: null,
    retries: 0, toolErrors: 0, answer: null, answerBody: null, answerTruncated: false,
    cacheRead: null, cacheWrite: null, cacheHit: null, wall: 1_000, toolPending: 0,
    running: false, interrupted: false, aborted: false, provider: null, modelId: null,
    ...overrides,
  };
}

/** One prompt + one step node set. */
function snapshotNodes(): StatsViewNode[] {
  return [
    {
      key: 'prompt:1', kind: 'stats-prompt', id: '1', target: 'stats', anchorSeq: 1,
      location: { kind: 'turn', turn: { turn: 1 } },
      data: { kind: 'prompt', turn: 1, prompt: '测试提问', images: [], source: 'user', sender: null },
    },
    {
      key: 'step:1:1', kind: 'stats-step', id: '1:1', target: 'stats', anchorSeq: 1,
      location: { kind: 'step', turn: { turn: 1 }, step: { step: 1 } },
      data: { kind: 'step', metrics: stepMetrics({ answer: '回答', answerBody: '回答' }) },
    },
  ];
}

describe('StatsTable view state', () => {
  it('starts with totals and events off, newest turn open', () => {
    expect(createViewState()).toEqual({
      mode: 'newest', openTurns: {}, stepViews: {}, showTotals: false, showEvents: false,
      showContextDelta: false, contextMode: 'latest',
    });
  });

  it('resolves default open state by mode', () => {
    expect(defaultTurnOpen('newest', 3, 3)).toBe(true);
    expect(defaultTurnOpen('newest', 2, 3)).toBe(false);
    expect(defaultTurnOpen('all', 1, 3)).toBe(true);
    expect(defaultTurnOpen('none', 3, 3)).toBe(false);
  });

  it('measures running rows from the clock and measured rows from the wall', () => {
    expect(isTimeRunning({ running: true, startTime: 1_000, wall: null, ttft: null, model: null, tool: null, toolWall: null })).toBe(true);
    expect(isTimeRunning({ running: true, startTime: 1_000, wall: 500, ttft: null, model: null, tool: null, toolWall: null })).toBe(false);
    expect(totalSpan({ running: true, startTime: 1_000, wall: null, ttft: null, model: null, tool: null, toolWall: null }, 3_500)).toBe(2_500);
    expect(totalSpan({ running: false, startTime: null, wall: 900, ttft: null, model: null, tool: null, toolWall: null }, 3_500)).toBe(900);
    expect(totalSpan({ running: false, startTime: 1_000, wall: null, ttft: null, model: null, tool: null, toolWall: null }, 3_500)).toBeNull();
  });

  it('renders the semantic table with dashes for unrecorded cells', () => {
    const snapshot = buildStatsSnapshot(snapshotNodes());
    const html = renderToStaticMarkup(
      <StatsTable
        turns={snapshot.turns}
        totals={aggregateTotals(snapshot.turns)}
        fullTotals={false}
        view={{ ...createViewState(), showTotals: true }}
        now={5_000}
        isTurnOpen={() => true}
        onToggleTurn={() => undefined}
        onToggleStep={() => undefined}
        onControlStep={() => undefined}
      />,
    );
    expect(html).toContain('会话统计');
    expect(html).toContain('第 1 轮');
    expect(html).toContain('第 1 步');
    expect(html).toContain('测试提问');
    expect(html).toContain('窗口合计');
    expect(html).toContain('—');
    expect(html).not.toContain('NaN');
  });
});