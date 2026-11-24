import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { DocumentPreview } from './DocumentPreview';
import { documentPreviews } from './document/previews';
import { HTML_UNVIEWABLE_REASON } from './html/index';
import { LAZY_REASON, UNVIEWABLE_BINARY_REASON } from './document/unviewable';

function render(path: string, text?: string): string {
  return renderToStaticMarkup(<DocumentPreview path={path}
    content={text === undefined ? undefined : { kind: 'text', text }} />);
}

describe('DocumentPreview routing and fallback', () => {
  it('renders the phase 1 text preview for known text suffixes', () => {
    const html = render('notes.txt', 'alpha\nbeta');
    expect(html).toContain('data-document-preview');
    expect(html).toContain('data-textpreview');
    expect(html).toContain('alpha');
    expect(html).toContain('beta');
  });

  it('falls back to plain text for unknown suffixes', () => {
    const html = render('notes.unknownext', 'fallback works');
    expect(html).toContain('data-textpreview');
    expect(html).toContain('fallback works');
  });

  it('renders the code preview for source suffixes', () => {
    const html = render('src/main.ts', 'const answer: number = 42;');
    expect(html).toContain('data-code-preview');
    expect(html).toContain('language-typescript');
  });

  it('renders markdown with a frontmatter panel', () => {
    const html = render('notes.md', '---\ntitle: Hello\n---\n# Body');
    expect(html).toContain('data-markdown-preview');
    expect(html).toContain('data-document-frontmatter');
    expect(html).toContain('<h1>Body</h1>');
  });

  it('makes html unviewable with an explicit safety reason and no iframe', () => {
    const html = render('web/index.html', '<h1>should not render</h1>');
    expect(html).toContain('data-document-unviewable');
    expect(html).toContain(HTML_UNVIEWABLE_REASON);
    expect(html).not.toContain('<iframe');
    expect(html).not.toContain('should not render');
  });

  it('routes pdf, excel, and office to ready renderers that load their reader chunks', () => {
    const cases: Array<[string, string]> = [
      ['report.pdf', 'document-preview/pdf'],
      ['book.xlsx', 'document-preview/excel'],
      ['data.csv', 'document-preview/excel'],
      ['letter.docx', 'document-preview/office'],
      ['slides.pptx', 'document-preview/office'],
    ];
    for (const [path, id] of cases) {
      const route = documentPreviews.resolve(path);
      expect(route.kind).toBe('definition');
      if (route.kind === 'definition') {
        expect(route.definition.id).toBe(id);
        expect(route.definition.status ?? 'ready').toBe('ready');
        expect(route.definition.renderer).toBeDefined();
      }
      const html = render(path, 'placeholder');
      expect(html).toContain('data-document-preview');
      expect(html).toContain('正在加载');
      expect(html).not.toContain(LAZY_REASON);
      expect(html).not.toContain('data-document-unviewable');
    }
  });

  it('shows the binary reason for known binary suffixes without a renderer', () => {
    const html = render('archive.zip', 'not really text');
    expect(html).toContain('data-document-unviewable');
    expect(html).toContain(UNVIEWABLE_BINARY_REASON);
  });

  it('requests bytes for image previews and reports text content as unusable', () => {
    const textHtml = render('logo.png', 'not bytes');
    expect(textHtml).toContain('data-document-unviewable');
    expect(textHtml).toContain('图片预览需要原始字节');

    const bytesHtml = renderToStaticMarkup(<DocumentPreview path="logo.png"
      content={{ kind: 'bytes', data: new Uint8Array([137, 80, 78, 71]) }} />);
    expect(bytesHtml).toContain('data-image-preview');
    expect(bytesHtml).toContain('正在解码图片');
  });

  it('reports absence of content instead of rendering an empty body', () => {
    const html = renderToStaticMarkup(<DocumentPreview path="notes.txt" />);
    expect(html).toContain('没有可读取的内容');
  });
});