import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import MarkdownContent from './MarkdownContent';

describe('MarkdownContent', () => {
  it('renders fenced code blocks and basic formatting', () => {
    const html = renderToStaticMarkup(<MarkdownContent content={'## Summary\n\nUse **bold** and `inline`.\n\n- one\n- two\n\n```ts\nconst answer = 42;\n```'} />);

    expect(html).toContain('<h2>Summary</h2>');
    expect(html).toContain('<strong>bold</strong>');
    expect(html).toContain('<code>inline</code>');
    expect(html).toContain('<ul><li>one</li><li>two</li></ul>');
    expect(html).toContain('<pre data-language="ts"><code>const answer = 42;</code></pre>');
  });

  it('renders raw HTML as text and rejects unsafe link protocols', () => {
    const html = renderToStaticMarkup(<MarkdownContent content={'<script>alert(1)</script> [bad](javascript:alert(1))'} />);

    expect(html).toContain('&lt;script&gt;');
    expect(html).not.toContain('<script>');
    expect(html).not.toContain('href="javascript:');
    // 不安全链接退化为它自己的标签文字，而不是留下原始 markdown。
    expect(html).toContain('bad');
    expect(html).not.toContain('[bad]');
  });

  it('renders absolute HTTP(S) links with an external-link glyph', () => {
    const html = renderToStaticMarkup(<MarkdownContent content={'See [docs](https://example.com/guide "指南") for details.'} />);

    expect(html).toContain('href="https://example.com/guide"');
    expect(html).toContain('target="_blank"');
    expect(html).toContain('rel="noopener noreferrer"');
    expect(html).toContain('title="指南"');
    expect(html).toContain('>docs</a>');
    expect(html).toContain('<svg');
  });

  it('degrades fragment and relative links to plain text', () => {
    const html = renderToStaticMarkup(<MarkdownContent content={'Jump to [note](#note-1) or [local](./README.md).'} />);

    expect(html).not.toContain('href=');
    expect(html).toContain('note');
    expect(html).toContain('local');
  });

  it('renders absolute HTTP(S) images inside the lightbox trigger and drops other sources', () => {
    const html = renderToStaticMarkup(<MarkdownContent content={'![diagram](https://example.com/d.png)\n\n![pixel](data:image/png;base64,AAAA)'} />);

    expect(html).toContain('src="https://example.com/d.png"');
    expect(html).toContain('aria-label="放大图片：diagram"');
    // data: 图片不进入 DOM，只留下 alt 文本。
    expect(html).not.toContain('data:image/png');
    expect(html).toContain('pixel');
  });
});
