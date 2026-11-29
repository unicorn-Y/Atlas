import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import ConversationMessage from './ConversationMessage';

const PATH = 'C:\\work\\.atlas\\visualize\\demo-chart.html';
const directive = `::visualize${JSON.stringify({ path: PATH, title: 'Demo Chart' })}`;

describe('ConversationMessage Gen UI hook', () => {
  it('projects a ::visualize reference into a card and keeps surrounding prose', () => {
    const html = renderToStaticMarkup(<ConversationMessage role="assistant" username="User" content={`Before\n${directive}\nAfter`} />);
    expect(html).toContain('Before');
    expect(html).toContain('After');
    expect(html).not.toContain('::visualize');
    expect(html).toContain('data-testid="gen-ui-card"');
  });

  it('shows a pending placeholder instead of raw JSON while streaming', () => {
    const html = renderToStaticMarkup(<ConversationMessage role="assistant" username="User" content={`Working\n${directive}`} streaming />);
    expect(html).toContain('正在生成可视化');
    expect(html).not.toContain('::visualize');
  });

  it('hides invalid references behind an accessible notice', () => {
    const html = renderToStaticMarkup(<ConversationMessage role="assistant" username="User" content={'::visualize{"path":"relative.html"}'} />);
    expect(html).toContain('可视化引用无效');
    expect(html).not.toContain('relative.html');
  });

  it('leaves ordinary messages unchanged', () => {
    const html = renderToStaticMarkup(<ConversationMessage role="assistant" username="User" content="Hello **there**" />);
    expect(html).toContain('<strong>there</strong>');
    expect(html).not.toContain('gen-ui-card');
  });
});
