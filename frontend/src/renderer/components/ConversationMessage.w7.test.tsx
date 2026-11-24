import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import ConversationMessage from './ConversationMessage';

/** Delta frames produced during one streaming reply. */
const DELTAS = [
  '## 流式标题\n\n正文 **加粗',
  '的结论**：\n\n```ts\nconst answer = 42;',
  '\nconst next = 43;\n```',
  '\n\n最后补充 `inline` 代码。',
];

const renderChunks = (count: number, streaming: boolean) => renderToStaticMarkup(
  <ConversationMessage role="assistant" username="User" content={DELTAS.slice(0, count).join('')} streaming={streaming} />,
);

describe('ConversationMessage streaming chunks', () => {
  it('renders every delta as Markdown without leaking fence markers or raw syntax', () => {
    const first = renderChunks(1, true);
    expect(first).toContain('<h2>流式标题</h2>');
    expect(first).toContain('<strong>加粗</strong>');
    expect(first).not.toContain('## 流式标题');
    expect(first).toContain('data-message-content');

    const second = renderChunks(2, true);
    expect(second).toContain('<strong>加粗的结论</strong>');
    expect(second).toContain('class="hljs language-ts"');
    expect(second).not.toContain('```');

    const third = renderChunks(3, true);
    expect(third).toContain('hljs-keyword');
    expect(third).not.toContain('```');
    expect(third).toContain('next');
  });

  it('keeps the same message shell when the stream settles into static Markdown', () => {
    const streaming = renderChunks(DELTAS.length, true);
    const settled = renderChunks(DELTAS.length, false);
    for (const html of [streaming, settled]) {
      expect(html).toContain('data-message-role="assistant"');
      expect(html).toContain('prose-atlas');
      expect(html).toContain('<h2>流式标题</h2>');
      expect(html).toContain('language-ts');
      expect(html).toContain('<code>inline</code>');
    }
    // Settled output is stable between renders (the streaming flag no longer re-parses syntax).
    expect(renderChunks(DELTAS.length, false)).toBe(settled);
  });
});