import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { ApprovalWarning } from './ApprovalWarning';

describe('ApprovalWarning', () => {
  it('renders the label, title and every non-empty paragraph', () => {
    const html = renderToStaticMarkup(<ApprovalWarning warning={{
      label: '高风险',
      title: '会覆盖已保存的文件',
      detail: ' 第一段 \n\n\n 第二段\n\n',
    }} />);
    expect(html).toContain('role="note"');
    expect(html).toContain('aria-label="高风险"');
    expect(html).toContain('会覆盖已保存的文件');
    // title plus the two non-empty detail paragraphs
    expect(html.match(/<p /g)).toHaveLength(3);
    expect(html).toContain('第一段');
    expect(html).toContain('第二段');
  });

  it('renders only the heading when the detail is blank', () => {
    const html = renderToStaticMarkup(<ApprovalWarning warning={{
      label: '注意', title: '仅提示', detail: '\n\n',
    }} />);
    expect(html).toContain('仅提示');
    expect(html.match(/<p /g)).toHaveLength(1);
  });

  it('repeats duplicate paragraph text without dropping either copy', () => {
    const html = renderToStaticMarkup(<ApprovalWarning warning={{
      label: '注意', title: '重复段落', detail: '同一段\n\n同一段',
    }} />);
    expect(html.match(/同一段/g)).toHaveLength(2);
  });
});