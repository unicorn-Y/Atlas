import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import type { UsageRow } from '@atlas/backend-adapter';
import {
  DailyUsageChart,
  ModelDayBars,
  UsageFactsSummary,
  dailyModelSeries,
  type UsageStatsDaily,
  type UsageStatsSnapshot,
} from './UsagePanel';

const daily: UsageStatsDaily[] = [
  {
    date: '2026-11-26',
    models: {
      'claude-sonnet-4': { input_tokens: 100, output_tokens: 20, tokens: 120, turns: 1, cost: 0.0006 },
      'deepseek-chat': { input_tokens: 60, output_tokens: 20, tokens: 80, turns: 1, cost: 0.00002 },
    },
    totals: { input_tokens: 160, output_tokens: 40, tokens: 200, turns: 2, cost: 0.00062 },
  },
  {
    date: '2026-11-27',
    models: {
      'claude-sonnet-4': { input_tokens: 40, output_tokens: 10, tokens: 50, turns: 1, cost: 0.0003 },
    },
    totals: { input_tokens: 40, output_tokens: 10, tokens: 50, turns: 1, cost: 0.0003 },
  },
];

const stats: UsageStatsSnapshot = {
  source: 'agent-db',
  range: { days: 7, start: '2026-11-22', end: '2026-11-28' },
  totals: {
    input_tokens: 3500, output_tokens: 350, tokens: 3850, cost: 0.42, known_cost: 0.42,
    turns: 3, tools: 5, tool_errors: 1, tool_duration_ms: 540,
    approvals: 2, approval_wait_ms: 1000, approvals_allowed: 1,
    approvals_rejected: 1, avg_turn_latency_ms: 800,
  },
  daily,
  models: [
    { model: 'claude-sonnet-4', input_tokens: 140, output_tokens: 30, tokens: 170, turns: 2, cost: 0.0009 },
    { model: 'deepseek-chat', input_tokens: 60, output_tokens: 20, tokens: 80, turns: 1, cost: 0.00002 },
  ],
  tools: [
    { tool_name: 'read_file', count: 4, duration_ms: 40, avg_duration_ms: 10, errors: 0 },
    { tool_name: 'local_exec', count: 1, duration_ms: 500, avg_duration_ms: 500, errors: 1 },
  ],
  approvals: {
    by_decision: [
      { decision: 'allowed-once', count: 1, wait_ms: 900 },
      { decision: 'rejected', count: 1, wait_ms: 100 },
    ],
    allowed: 1, rejected: 1, cancelled: 0, unavailable: 0, wait_ms: 1000,
  },
};

const legacyRows: UsageRow[] = [
  {
    key: '2026-11-26', label: '2026-11-26', runs: 1, input_tokens: 100,
    output_tokens: 20, cached_input_tokens: 0, cache_hit_rate: null, est_cost: 0.001,
  },
];

describe('UsagePanel daily multi-model bars', () => {
  it('builds one series per model across the daily snapshot', () => {
    const series = dailyModelSeries(daily);
    // Biggest consumer first: claude-sonnet-4 has 170 tokens, deepseek-chat 80.
    expect(series.models).toEqual(['claude-sonnet-4', 'deepseek-chat']);
    expect(series.max).toBe(200);
    expect(series.days[0].total).toBe(200);
    expect(series.days[0].segments.map((segment) => [segment.model, segment.tokens])).toEqual([
      ['claude-sonnet-4', 120],
      ['deepseek-chat', 80],
    ]);
    expect(series.days[1].segments.map((segment) => segment.model)).toEqual(['claude-sonnet-4']);
    expect(series.totals['claude-sonnet-4']).toBe(170);
  });

  it('renders stacked segments and a legend instead of the single-series chart', () => {
    const html = renderToStaticMarkup(<ModelDayBars daily={daily} />);
    expect(html).toContain('data-usage-model-chart');
    expect(html).toContain('data-usage-series="claude-sonnet-4"');
    expect(html).toContain('data-usage-series="deepseek-chat"');
    expect(html).not.toContain('data-usage-day-bars');
    // Two days: the first stacks both models, the second only one.
    expect((html.match(/data-usage-series=/g) ?? []).length).toBe(3);
    expect(html).toContain('data-usage-legend="claude-sonnet-4"');
    expect(html).toContain('data-usage-legend="deepseek-chat"');
    expect(html).toContain('data-usage-day="2026-11-26"');
  });

  it('falls back to the legacy single-series rows when stats are unavailable', () => {
    const chart = renderToStaticMarkup(
      <DailyUsageChart stats={stats} legacyRows={legacyRows} label={(row) => row.label} />,
    );
    expect(chart).toContain('data-usage-model-chart');
    expect(chart).not.toContain('data-usage-day-bars');

    const fallback = renderToStaticMarkup(
      <DailyUsageChart stats={null} legacyRows={legacyRows} label={(row) => row.label} />,
    );
    expect(fallback).toContain('data-usage-day-bars');
    expect(fallback).not.toContain('data-usage-model-chart');
  });
});

describe('UsagePanel turn/tool/approval summary', () => {
  it('shows the turn, tool and approval totals with the tool breakdown', () => {
    const html = renderToStaticMarkup(<UsageFactsSummary stats={stats} />);
    expect(html).toContain('data-usage-facts');
    expect(html).toContain('任务轮次 / 工具 / 审批');
    expect(html).toContain('来源：agent-db');
    expect(html).toContain('Turn 轮次');
    expect(html).toContain('工具调用');
    expect(html).toContain('审批决策');
    expect(html).toContain('3');           // turns
    expect(html).toContain('5');           // tools
    expect(html).toContain('允许 1 · 拒绝 1');
    expect(html).toContain('data-usage-tool="read_file"');
    expect(html).toContain('data-usage-tool="local_exec"');
    expect(html).toContain('失败 1');
  });

  it('renders nothing for the chart when neither source has tokens', () => {
    const empty: UsageStatsSnapshot = {
      ...stats,
      daily: [
        { date: '2026-11-27', models: {}, totals: { input_tokens: 0, output_tokens: 0, tokens: 0, turns: 0, cost: 0 } },
      ],
      totals: { ...stats.totals, input_tokens: 0, output_tokens: 0, tokens: 0, turns: 0 },
    };
    expect(renderToStaticMarkup(
      <DailyUsageChart stats={empty} legacyRows={[]} label={(row) => row.label} />,
    )).toBe('');
  });
});