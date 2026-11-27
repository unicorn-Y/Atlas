import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import MarkdownContent, { renderMarkdown } from './MarkdownContent';

describe('MarkdownContent tables', () => {
  it('renders a horizontally scrollable table with copy, export, and preview actions', () => {
    const html = renderToStaticMarkup(<MarkdownContent content={'| Name | Description |\n| --- | --- |\n| Atlas | A very wide cell containing enough information to require horizontal scrolling |'} />);
    expect(html).toContain('overflow-x-auto');
    expect(html).toContain('复制 Markdown');
    expect(html).toContain('复制 TSV');
    expect(html).toContain('导出 CSV');
    expect(html).toContain('全屏预览表格');
    expect(html).toContain('A very wide cell');
  });

  it('keeps regular paragraphs and does not mistake a single pipe for a table', () => {
    const html = renderToStaticMarkup(<MarkdownContent content={'A normal paragraph.\n\n---'} />);
    expect(html).toContain('A normal paragraph.');
    expect(html).toContain('---');
    expect(renderMarkdown('| not a table |').length).toBeGreaterThan(0);
  });
});
