import { describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { OfficeBody } from './OfficeBody';
import { contentCacheKey, OfficePreviewCache } from './cache';
import { OfficePreviewError } from './error';
import {
  parseDocxXml, parseOdpXml, parseOdtXml, parseOffice, parsePptxSlideXml,
} from './extract';
import { isLegacyOffice, officeFormat } from './format';
import { FontNotice } from './FontNotice';
import { missingOfficeFonts } from './font';
import { readZip, zipNames, zipText } from './zip';

/** Build a ZIP with stored (uncompressed) entries for tests. */
function storedZip(files: Record<string, string>): Uint8Array {
  const encoder = new TextEncoder();
  const chunks: Uint8Array[] = [];
  const directory: Uint8Array[] = [];
  let offset = 0;
  for (const [name, text] of Object.entries(files)) {
    const nameBytes = encoder.encode(name);
    const data = encoder.encode(text);
    const local = new Uint8Array(30 + nameBytes.length + data.length);
    const localView = new DataView(local.buffer);
    localView.setUint32(0, 0x04034b50, true);
    localView.setUint16(4, 20, true);
    localView.setUint16(6, 0x800, true);
    localView.setUint16(8, 0, true);
    localView.setUint32(14, 0, true);
    localView.setUint32(18, data.length, true);
    localView.setUint32(22, data.length, true);
    localView.setUint16(26, nameBytes.length, true);
    local.set(nameBytes, 30);
    local.set(data, 30 + nameBytes.length);
    chunks.push(local);

    const central = new Uint8Array(46 + nameBytes.length);
    const centralView = new DataView(central.buffer);
    centralView.setUint32(0, 0x02014b50, true);
    centralView.setUint16(4, 20, true);
    centralView.setUint16(6, 20, true);
    centralView.setUint16(8, 0x800, true);
    centralView.setUint16(10, 0, true);
    centralView.setUint32(16, 0, true);
    centralView.setUint32(20, data.length, true);
    centralView.setUint32(24, data.length, true);
    centralView.setUint16(28, nameBytes.length, true);
    centralView.setUint32(42, offset, true);
    central.set(nameBytes, 46);
    directory.push(central);
    offset += local.length;
  }
  const centerSize = directory.reduce((sum, part) => sum + part.length, 0);
  const eocd = new Uint8Array(22);
  const eocdView = new DataView(eocd.buffer);
  eocdView.setUint32(0, 0x06054b50, true);
  eocdView.setUint16(8, Object.keys(files).length, true);
  eocdView.setUint16(10, Object.keys(files).length, true);
  eocdView.setUint32(12, centerSize, true);
  eocdView.setUint32(16, offset, true);
  const total = centerSize + 22;
  const output = new Uint8Array(offset + total);
  let write = 0;
  for (const part of [...chunks, ...directory, eocd]) { output.set(part, write); write += part.length; }
  return output;
}

const DOCX_XML = `<w:document xmlns:w="w"><w:body>
  <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri"/></w:rPr><w:t>Title &amp; More</w:t></w:r></w:p>
  <w:p><w:r><w:t>Hello</w:t></w:r><w:r><w:tab/></w:r><w:r><w:t>world</w:t></w:r></w:p>
  <w:tbl><w:tr><w:tc><w:p><w:r><w:t>A1</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>B1</w:t></w:r></w:p></w:tc></w:tr>
  <w:tr><w:tc><w:p><w:r><w:t>A2</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>B2</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
</w:body></w:document>`;

describe('zip reader', () => {
  it('indexes stored entries and decodes XML text', async () => {
    const entries = await readZip(storedZip({ 'word/document.xml': DOCX_XML, 'content.xml': '<x/>' }));
    expect([...entries.keys()].sort()).toEqual(['content.xml', 'word/document.xml']);
    expect(zipText(entries, 'WORD/DOCUMENT.XML')).toContain('Title');
    expect(zipNames(entries, /\.xml$/)).toEqual(['content.xml', 'word/document.xml']);
    expect(() => zipText(entries, 'missing.xml')).toThrow();
  });

  it('rejects non-ZIP input explicitly', async () => {
    await expect(readZip(new Uint8Array([1, 2, 3, 4]))).rejects.toMatchObject({ code: 'invalid' });
  });
});

describe('docx extraction', () => {
  it('extracts headings, paragraphs with tabs, tables, fonts, and entities', () => {
    const document = parseDocxXml(DOCX_XML);
    expect(document.kind).toBe('document');
    expect(document.blocks[0]).toMatchObject({ kind: 'paragraph', text: 'Title & More', heading: 1 });
    expect(document.blocks[1]).toMatchObject({ kind: 'paragraph', text: 'Hello\tworld' });
    expect(document.blocks[2]).toMatchObject({ kind: 'table', rows: [['A1', 'B1'], ['A2', 'B2']] });
    expect(document.fonts).toContain('Calibri');
    expect(document.truncated).toBe(false);
  });

  it('truncates to the text budget and marks the result', () => {
    const document = parseDocxXml(DOCX_XML, { maxBytes: 1_000, maxTextChars: 6, maxBlocks: 100 });
    expect(document.truncated).toBe(true);
    expect(document.charCount).toBeLessThanOrEqual(6);
  });
});

describe('pptx extraction', () => {
  it('reads slide title placeholders, levels, and fonts', () => {
    const slide = parsePptxSlideXml(`<p:sld xmlns:p="p" xmlns:a="a"><p:cSld><p:sp><p:txBody>
      <a:p><a:pPr><a:defRPr><a:latin typeface="Aptos"/></a:defRPr></a:pPr><p:ph type="title"/><a:r><a:t>Quarterly</a:t></a:r></a:p>
      <a:p><a:pPr lvl="1"/><a:r><a:t>Revenue up</a:t></a:r></a:p>
    </p:txBody></p:sp></p:cSld></p:sld>`, 3);
    expect(slide.number).toBe(3);
    expect(slide.title).toBe('Quarterly');
    expect(slide.lines.map((line) => line.text)).toEqual(['Quarterly', 'Revenue up']);
    expect(slide.lines[1]?.level).toBe(1);
  });
});

describe('odt / odp extraction', () => {
  it('extracts headings, inline text, and tables from ODT content.xml', () => {
    const document = parseOdtXml(`<office:body>
      <text:h text:outline-level="2">Heading</text:h>
      <text:p>Hello <text:span>world</text:span><text:s/><text:tab/>end</text:p>
      <table:table><table:table-row><table:table-cell><text:p>A</text:p></table:table-cell>
      <table:table-cell><text:p>B</text:p></table:table-cell></table:table-row></table:table>
    </office:body>`);
    expect(document.blocks[0]).toMatchObject({ kind: 'paragraph', text: 'Heading', heading: 2 });
    expect(document.blocks[1]).toMatchObject({ kind: 'paragraph', text: 'Hello world \tend' });
    expect(document.blocks[2]).toMatchObject({ kind: 'table', rows: [['A', 'B']] });
  });

  it('extracts ODP page text into slides', () => {
    const preview = parseOdpXml(`<draw:page><text:p>Slide one</text:p><text:p>Body</text:p></draw:page>
      <draw:page><text:p>Slide two</text:p></draw:page>`);
    expect(preview.slides.map((slide) => slide.title)).toEqual(['Slide one', 'Slide two']);
  });
});

describe('parseOffice', () => {
  it('parses a docx container end-to-end', async () => {
    const preview = await parseOffice(storedZip({ 'word/document.xml': DOCX_XML }), 'docx');
    expect(preview.kind).toBe('document');
    if (preview.kind === 'document') expect(preview.blocks.length).toBeGreaterThan(0);
  });

  it('refuses legacy binary formats with a dedicated code', async () => {
    expect(isLegacyOffice(officeFormat('report.doc'))).toBe(true);
    expect(isLegacyOffice(officeFormat('slides.pptx'))).toBe(false);
    await expect(parseOffice(new Uint8Array([1]), 'doc')).rejects.toMatchObject({ code: 'legacy' });
  });

  it('maps corrupt containers to invalid and respects cancellation', async () => {
    await expect(parseOffice(new Uint8Array([1, 2, 3]), 'docx')).rejects.toBeInstanceOf(OfficePreviewError);
    const controller = new AbortController();
    controller.abort();
    await expect(parseOffice(storedZip({ 'word/document.xml': DOCX_XML }), 'docx', undefined, { signal: controller.signal }))
      .rejects.toMatchObject({ name: 'AbortError' });
  });
});

describe('OfficePreviewCache', () => {
  it('shares one load between concurrent retainers and keeps an LRU bound', async () => {
    const cache = new OfficePreviewCache<string>({ maxEntries: 2, maxBytes: 100 }, (value) => value.length);
    const load = vi.fn(async () => 'alpha');
    const [first, second] = await Promise.all([cache.retain('a', load), cache.retain('a', load)]);
    expect(load).toHaveBeenCalledOnce();
    expect(first.value).toBe('alpha');
    expect(second.value).toBe('alpha');
    first.release();
    second.release();
    await cache.retain('b', async () => 'beta').then((lease) => lease.release());
    await cache.retain('c', async () => 'gamma').then((lease) => lease.release());
    expect(cache.size).toBe(2);
    expect(cache.peek('a')).toBeUndefined();
    expect(cache.peek('b')).toBe('beta');
    expect(cache.peek('c')).toBe('gamma');
  });

  it('never evicts a retained entry and rejects oversize results from caching', async () => {
    const cache = new OfficePreviewCache<string>({ maxEntries: 2, maxBytes: 10 }, (value) => value.length);
    const held = await cache.retain('held', async () => '0123456789'); // exactly at limit
    await cache.retain('other', async () => 'xx').then((lease) => lease.release());
    await cache.retain('third', async () => 'yy').then((lease) => lease.release());
    expect(cache.peek('held')).toBe('0123456789');
    held.release();
    const huge = await cache.retain('huge', async () => 'z'.repeat(11));
    expect(huge.value).toHaveLength(11);
    huge.release();
    expect(cache.peek('huge')).toBeUndefined();
  });

  it('aborts in-flight loads on dispose and refuses later retains', async () => {
    const cache = new OfficePreviewCache<string>();
    const pending = cache.retain('slow', (signal) => new Promise<string>((_, reject) => {
      signal.addEventListener('abort', () => reject(new DOMException('gone', 'AbortError')), { once: true });
    }));
    const closing = cache.dispose();
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
    await closing;
    await expect(cache.retain('after', async () => 'x')).rejects.toMatchObject({ name: 'AbortError' });
  });

  it('derives content-sensitive cache keys', () => {
    const left = contentCacheKey('a.docx', new Uint8Array([1, 2, 3]));
    const right = contentCacheKey('a.docx', new Uint8Array([1, 2, 4]));
    expect(left).not.toBe(right);
    expect(contentCacheKey('a.docx', new Uint8Array([1, 2, 3]))).toBe(left);
  });
});

describe('font notice', () => {
  it('reports unknown fonts only and keeps common fonts quiet', () => {
    const neverInstalled = (): boolean => false;
    expect(missingOfficeFonts(['Calibri', 'Arial', 'Exotic Font'], neverInstalled)).toEqual(['Exotic Font']);
    expect(missingOfficeFonts(['Arial', 'Calibri'], () => true)).toEqual([]);
  });

  it('renders a warning button with counts and the font list when expanded markup exists', () => {
    const html = renderToStaticMarkup(<FontNotice fonts={['Exotic Font']} />);
    expect(html).toContain('data-office-font-notice');
    expect(html).toContain('1 个字体可能缺失');
  });
});

describe('OfficeBody', () => {
  it('uses the explicit legacy degradation for .doc bytes', () => {
    const html = renderToStaticMarkup(<OfficeBody path="report.doc" definition={{
      id: 'document-preview/office', extensions: ['doc'], title: () => 'Office', loading: 'bytes',
    }} content={{ kind: 'bytes', data: new Uint8Array([1]) }} />);
    expect(html).toContain('data-office-legacy');
    expect(html).toContain('旧二进制格式');
    expect(html).toContain('用外部程序打开');
  });

  it('explains that text content is not an Office container', () => {
    const html = renderToStaticMarkup(<OfficeBody path="report.docx" definition={{
      id: 'document-preview/office', extensions: ['docx'], title: () => 'Office', loading: 'bytes',
    }} content={{ kind: 'text', text: 'nope' }} />);
    expect(html).toContain('Office 预览需要原始字节');
  });
});