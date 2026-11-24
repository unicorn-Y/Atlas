import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { TextPreview } from './TextPreview';
import { textPreviewDefinition } from './index';

const definition = textPreviewDefinition();

function render(text: string, extra: { highlightLine?: number; pageLines?: number; truncated?: boolean } = {}): string {
  return renderToStaticMarkup(<TextPreview path="notes.txt" definition={definition}
    content={{ kind: 'text', text, truncated: extra.truncated }} pageLines={extra.pageLines} highlightLine={extra.highlightLine} />);
}

describe('TextPreview paged rendering', () => {
  it('shows one page at a time with a page indicator', () => {
    const html = render('one\ntwo\nthree\nfour\nfive', { pageLines: 2 });
    expect(html).toContain('data-textpreview');
    expect(html).toContain('one');
    expect(html).toContain('two');
    expect(html).not.toContain('three');
    expect(html).toContain('1 / 3');
  });

  it('renders 1-based line numbers', () => {
    const html = render('alpha\nbeta', { pageLines: 10 });
    expect(html).toContain('>1<');
    expect(html).toContain('>2<');
  });

  it('marks the requested source line', () => {
    const html = render('alpha\nbeta\ngamma', { pageLines: 10, highlightLine: 2 });
    expect(html).toContain('data-textpreview-line="2"');
    expect(html).toContain('bg-brand-soft');
  });

  it('reports truncation without pretending the file ended', () => {
    const html = render('alpha\nbeta', { truncated: true });
    expect(html).toContain('已截断');
    expect(html).toContain('512 KB');
  });

  it('refuses to render binary bytes as text', () => {
    const html = renderToStaticMarkup(<TextPreview path="notes.txt" definition={definition}
      content={{ kind: 'bytes', data: new Uint8Array([0, 1, 2]) }} />);
    expect(html).toContain('data-document-unviewable');
    expect(html).toContain('二进制');
  });

  it('shows an empty-file state', () => {
    const html = render('');
    expect(html).toContain('空文件');
    expect(html).toContain('文件是空的');
  });
});