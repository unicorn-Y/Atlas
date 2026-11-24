import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { MarkdownBody } from './MarkdownBody';
import { markdownPreviewDefinition } from './index';

function render(text: string): string {
  return renderToStaticMarkup(<MarkdownBody path="notes.md" definition={markdownPreviewDefinition()} content={{ kind: 'text', text }} />);
}

describe('MarkdownBody smoke rendering', () => {
  it('renders GFM headings, tables, and task lists', () => {
    const html = render([
      '# Title',
      '',
      '| a | b |',
      '| - | - |',
      '| 1 | 2 |',
      '',
      '- [x] done',
      '- [ ] todo',
    ].join('\n'));
    expect(html).toContain('<h1>Title</h1>');
    expect(html).toContain('<table>');
    expect(html).toContain('type="checkbox"');
  });

  it('renders a frontmatter field panel and leaves it out of the body', () => {
    const html = render('---\ntitle: Hello\ntags: [a, b]\n---\n# Body');
    expect(html).toContain('data-document-frontmatter');
    expect(html).toContain('title');
    expect(html).toContain('Hello');
    expect(html).toContain('tags');
    expect(html).not.toContain('<h1>Hello</h1>');
    expect(html).toContain('<h1>Body</h1>');
  });

  it('shows the verbatim source when the frontmatter is outside the YAML subset', () => {
    const html = render('---\nname: "unterminated\n---\n# Body');
    expect(html).toContain('data-document-frontmatter-invalid');
    expect(html).toContain('unterminated');
    expect(html).toContain('<h1>Body</h1>');
  });

  it('highlights fenced code through rehype-highlight', () => {
    const html = render('```ts\nconst answer: number = 42;\n```');
    expect(html).toContain('hljs');
    expect(html).toContain('language-ts');
    expect(html).toContain('answer');
  });

  it('renders inline and display math through KaTeX', () => {
    const html = render('Einstein wrote $E = mc^2$.\n\n$$\n\\int_0^1 x^2 dx\n$$');
    expect(html).toContain('class="katex"');
    expect(html).toContain('katex-display');
    expect(html).not.toContain('$E = mc^2$');
  });

  it('does not render raw HTML from the document', () => {
    const html = render('<script>alert(1)</script>\n\n<b>bold?</b>');
    expect(html).not.toContain('<script>');
    expect(html).not.toContain('<b>bold?</b>');
  });

  it('reports binary content as unviewable instead of decoding it', () => {
    const html = renderToStaticMarkup(<MarkdownBody path="notes.md" definition={markdownPreviewDefinition()}
      content={{ kind: 'bytes', data: new Uint8Array([0, 1, 2]) }} />);
    expect(html).toContain('data-document-unviewable');
    expect(html).toContain('二进制');
  });
});