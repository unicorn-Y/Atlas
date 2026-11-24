import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { StatsView } from './StatsView';
import { projectStats } from './stats-projection';

describe('StatsView', () => {
  it('renders an empty state without a table', () => {
    const html = renderToStaticMarkup(<StatsView snapshot={{ turns: [], stepCount: 0 }} />);
    expect(html).toContain('还没有可统计的数据');
    expect(html).not.toContain('<table');
  });

  it('renders projected turns and the footer summary', () => {
    const snapshot = projectStats({
      messages: [
        { id: 'm1', conversation_id: 'c', role: 'user', content: '你好', created_at: '2026-01-01T00:00:00Z' },
        { id: 'm2', conversation_id: 'c', role: 'assistant', content: '你好，我在。', created_at: '2026-01-01T00:00:01Z' },
      ],
      steps: [],
    });
    const html = renderToStaticMarkup(<StatsView snapshot={snapshot} now={1_800 } />);
    expect(html).toContain('第 1 轮');
    expect(html).toContain('你好，我在。');
    expect(html).toContain('1 轮 · 1 步');
    expect(html).toContain('—');
    expect(html).not.toContain('NaN');
  });
});