// @vitest-environment happy-dom
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import UsageModelPie from './UsageModelPie';
import UsageHeatmap from './UsageHeatmap';
import type { AppUsageHeatmap } from './stats-usage';

describe('UsageModelPie', () => {
  it('renders a donut slice and legend per model with shares', () => {
    const html = renderToStaticMarkup(<UsageModelPie rows={[
      { key: 'claude-sonnet-4', input_tokens: 100, output_tokens: 100 },
      { key: 'deepseek-chat', input_tokens: 50, output_tokens: 50 },
    ]} />);
    expect(html).toContain('data-usage-model-pie');
    expect(html).toContain('data-usage-pie-slice="claude-sonnet-4"');
    expect(html).toContain('data-usage-pie-slice="deepseek-chat"');
    expect(html).toContain('data-usage-pie-legend="claude-sonnet-4"');
    expect(html).toContain('67%');
  });

  it('collapses the tail into 其他模型', () => {
    const rows = Array.from({ length: 7 }, (_, index) => ({ key: `m-${index}`, input_tokens: 100 - index * 10, output_tokens: 0 }));
    const html = renderToStaticMarkup(<UsageModelPie rows={rows} limit={3} />);
    expect((html.match(/data-usage-pie-slice=/g) ?? [])).toHaveLength(4);
    expect(html).toContain('其他模型');
  });

  it('renders nothing without token rows', () => {
    expect(renderToStaticMarkup(<UsageModelPie rows={[]} />)).toBe('');
  });
});

describe('UsageHeatmap', () => {
  const heatmap: AppUsageHeatmap = {
    startDate: '2026-11-01',
    endDate: '2026-11-02',
    maxTokens: 100,
    weeks: [{
      weekIndex: 0,
      days: [
        { date: '2026-11-01', level: 4, totalTokens: 100, turnCount: 2, toolCallCount: 3 },
        { date: '2026-11-02', level: 1, totalTokens: 10, turnCount: 1, toolCallCount: 0 },
      ],
    }],
  };

  it('renders the 52-week calendar from app-stats heatmap cells', () => {
    const html = renderToStaticMarkup(<UsageHeatmap rows={[]} heatmap={heatmap} />);
    expect(html).toContain('data-usage-heatmap');
    expect(html).toContain('应用用量热力图');
    expect(html).toContain('热力图统计方式');
    expect(html).toContain('每日');
  });

  it('falls back to legacy daily rows when no heatmap snapshot exists', () => {
    const html = renderToStaticMarkup(<UsageHeatmap rows={[
      { key: '2026-11-28', label: '2026-11-28', runs: 2, input_tokens: 100, output_tokens: 50, cached_input_tokens: 0, cache_hit_rate: null, est_cost: null },
    ]} />);
    expect(html).toContain('近 52 周活动');
    expect(html).toContain('活跃');
  });
});
