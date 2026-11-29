import { describe, expect, it, afterEach } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  parseDocxXml, parsePptxSlideXml,
} from './extract';
import {
  hitTestSlideLayout, parsePptxLayoutPlaceholders, parsePptxPresentationSize, parsePptxSlideLayout, tableCellAt,
} from './slides';
import { DEFAULT_WORD_PAGE, pageContentSize, paginateWordDocument, parseWordPageSetup, parseWordStyles } from './word';
import { WordPaperView } from './WordPaperView';
import { SlideCanvas } from './SlideCanvas';
import { PresentationView } from './PresentationView';
import { documentViewerStore, sameDocumentPath } from '../document/viewerStore';
import {
  docxParagraphAnchor, parseDocumentAnchor, pptxShapeAnchor, xlsxCellAnchor,
} from '../document/anchors';

const DOCX_XML = `<w:document xmlns:w="w"><w:body>
  <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Title</w:t></w:r></w:p>
  <w:p><w:pPr><w:jc w:val="center"/><w:spacing w:before="240" w:after="120"/></w:pPr><w:r><w:rPr><w:b/><w:sz w:val="24"/></w:rPr><w:t>Centered bold</w:t></w:r></w:p>
  <w:tbl><w:tblGrid><w:gridCol w:w="2000"/><w:gridCol w:w="3000"/></w:tblGrid>
    <w:tr><w:tc><w:p><w:r><w:t>A1</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>B1</w:t></w:r></w:p></w:tc></w:tr>
  </w:tbl>
  <w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/><w:cols w:num="2" w:space="425"/></w:sectPr>
</w:body></w:document>`;

const STYLES_XML = `<w:styles xmlns:w="w"><w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/></w:rPr></w:rPrDefault></w:docDefaults>
  <w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:rPr><w:b/><w:sz w:val="40"/><w:color w:val="1F4E79"/></w:rPr></w:style>
</w:styles>`;

const SLIDE_XML = `<p:sld xmlns:p="p" xmlns:a="a" xmlns:r="r"><p:cSld><p:spTree>
  <p:sp><p:nvSpPr><p:cNvPr id="5" name="Under"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="914400" cy="914400"/></a:xfrm></p:spPr><p:txBody><a:p><a:r><a:t>Under</a:t></a:r></a:p></p:txBody></p:sp>
  <p:sp><p:nvSpPr><p:cNvPr id="6" name="Top"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="914400" cy="914400"/></a:xfrm></p:spPr><p:txBody><a:p><a:r><a:t>Top</a:t></a:r></a:p></p:txBody></p:sp>
  <p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="7" name="Table 1"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr><p:xfrm><a:off x="1000000" y="0"/><a:ext cx="914400" cy="457200"/></p:xfrm><a:graphic><a:graphicData><a:tbl><a:tblGrid><a:gridCol w="457200"/><a:gridCol w="457200"/></a:tblGrid>
    <a:tr h="228600"><a:tc><a:txBody><a:p><a:r><a:t>A1</a:t></a:r></a:p></a:txBody></a:tc><a:tc><a:txBody><a:p><a:r><a:t>B1</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
    <a:tr h="228600"><a:tc><a:txBody><a:p><a:r><a:t>A2</a:t></a:r></a:p></a:txBody></a:tc><a:tc><a:txBody><a:p><a:r><a:t>B2</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
  </a:tbl></a:graphicData></a:graphic></p:graphicFrame>
</p:spTree></p:cSld></p:sld>`;

describe('Word page setup and styles', () => {
  it('reads paper size, margins and columns from sectPr', () => {
    const setup = parseWordPageSetup('<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/><w:cols w:num="2" w:space="425"/></w:sectPr>');
    expect(setup).toMatchObject({ widthTwips: 11906, heightTwips: 16838, columns: 2, columnSpaceTwips: 425, paperName: 'A4' });
    expect(pageContentSize(setup).columnWidthPx).toBeGreaterThan(100);
  });

  it('resolves style inheritance and direct paragraph formatting', () => {
    const styles = parseWordStyles(STYLES_XML);
    const document = parseDocxXml(DOCX_XML, undefined, STYLES_XML);
    expect(document.sections?.[0]?.setup.columns).toBe(2);
    expect(document.blocks[0]).toMatchObject({ kind: 'paragraph', text: 'Title', heading: 1, anchor: 'p:1' });
    expect(document.blocks[0]?.kind === 'paragraph' ? document.blocks[0].format : undefined).toMatchObject({ bold: true, fontSizePt: 20, color: '#1F4E79' });
    expect(document.blocks[1]?.kind === 'paragraph' ? document.blocks[1].format : undefined).toMatchObject({ align: 'center', bold: true, fontSizePt: 12, spaceBeforeTwips: 240 });
    expect(document.blocks[2]).toMatchObject({ kind: 'table', anchor: 't:1', columnWidthsTwips: [2000, 3000] });
    expect(styles.styles.get('Heading1')?.name).toBe('heading 1');
  });

  it('paginates long documents into multiple pages and flows columns', () => {
    const paragraphs = Array.from({ length: 120 }, (_, index) => `<w:p><w:r><w:t>Paragraph ${index} with enough words to wrap across a narrow column on an A4 page.</w:t></w:r></w:p>`).join('');
    const document = parseDocxXml(`<w:document xmlns:w="w"><w:body>${paragraphs}<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"/><w:cols w:num="2" w:space="425"/></w:sectPr></w:body></w:document>`);
    const pages = paginateWordDocument(document);
    expect(pages.length).toBeGreaterThan(1);
    expect(pages[0]?.columns).toHaveLength(2);
    expect(pages[0]?.columns[0]?.length).toBeGreaterThan(0);
  });

  it('renders paper pages with page and column anchors', () => {
    const document = parseDocxXml(DOCX_XML, undefined, STYLES_XML);
    const html = renderToStaticMarkup(<WordPaperView path="report.docx" document={document} />);
    expect(html).toContain('data-office-paper');
    expect(html).toContain('data-office-page="1"');
    expect(html).toContain('data-office-column="2"');
    expect(html).toContain('data-office-anchor="p:1"');
  });
});

describe('PPTX real layout', () => {
  it('reads slide size and hit-tests overlapping shapes by z-order', () => {
    const size = parsePptxPresentationSize('<p:presentation xmlns:p="p"><p:sldSz cx="12192000" cy="6858000"/></p:presentation>');
    expect(size).toEqual({ widthEmu: 12192000, heightEmu: 6858000 });
    const layout = parsePptxSlideLayout(SLIDE_XML, { slideNumber: 3, widthEmu: 12192000, heightEmu: 6858000 });
    expect(layout.shapes.map((shape) => shape.id)).toEqual(['5', '6', '7']);
    const hit = hitTestSlideLayout(layout, 100, 100);
    expect(hit?.shape.id).toBe('6');
    expect(hit?.anchor).toBe('slide:3/shape:6');
  });

  it('locates table cells precisely', () => {
    const layout = parsePptxSlideLayout(SLIDE_XML, { slideNumber: 2, widthEmu: 12192000, heightEmu: 6858000 });
    const table = layout.shapes.find((shape) => shape.id === '7');
    expect(table?.kind).toBe('table');
    const cell = table === undefined ? undefined : tableCellAt(table, 1000000 + 457200 + 10, 228600 + 10);
    expect(cell).toMatchObject({ row: 2, column: 2, text: 'B2' });
    expect(hitTestSlideLayout(layout, 1000000 + 457200 + 10, 228600 + 10)?.anchor).toBe('slide:2/shape:7/table:R2C2');
  });

  it('inherits placeholder boxes from the slide layout', () => {
    const layoutXml = '<p:sld xmlns:p="p" xmlns:a="a"><p:cSld><p:spTree><p:sp><p:nvSpPr><p:cNvPr id="2" name="Title"/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr><p:spPr><a:xfrm><a:off x="100" y="200"/><a:ext cx="3000" cy="400"/></a:xfrm></p:spPr></p:sp></p:spTree></p:cSld></p:sld>';
    const slideXml = '<p:sld xmlns:p="p" xmlns:a="a"><p:cSld><p:spTree><p:sp><p:nvSpPr><p:cNvPr id="9" name="Title"/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr><p:txBody><a:p><a:r><a:t>Inherited</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>';
    const layout = parsePptxSlideLayout(slideXml, { slideNumber: 1, layoutPlaceholders: parsePptxLayoutPlaceholders(layoutXml) });
    expect(layout.shapes[0]?.box).toMatchObject({ x: 100, y: 200, width: 3000, height: 400 });
  });

  it('parses slide text plus layout and renders shapes and table cells', () => {
    const slide = parsePptxSlideXml(SLIDE_XML, 4, undefined, { widthEmu: 12192000, heightEmu: 6858000 });
    expect(slide.lines.map((line) => line.text)).toContain('Top');
    expect(slide.layout?.shapes).toHaveLength(3);
    const html = renderToStaticMarkup(<SlideCanvas slide={slide} scale={0.25} interactive />);
    expect(html).toContain('data-pptx-shape="6"');
    expect(html).toContain('data-pptx-cell="R1C1"');
    expect(html).toContain('data-pptx-canvas="4"');
  });

  it('renders the presentation workbench with thumbnails and speaker notes', () => {
    const first = parsePptxSlideXml(SLIDE_XML, 1, undefined, { widthEmu: 12192000, heightEmu: 6858000 });
    const second = { ...first, number: 2, notes: 'Remember to mention revenue.' };
    const html = renderToStaticMarkup(<PresentationView path="deck.pptx" slides={[first, second]} />);
    expect(html).toContain('data-pptx-workbench');
    expect(html).toContain('data-pptx-thumbnails');
    expect(html).toContain('data-pptx-slide="2"');
    expect(html).toContain('讲者备注');
    expect(html).toContain('Remember to mention revenue.');
  });
});

describe('document anchors and viewer store', () => {
  afterEach(() => { documentViewerStore.clear(); });
  it('formats and parses all supported anchor forms', () => {
    expect(docxParagraphAnchor(3)).toBe('p:3');
    expect(parseDocumentAnchor('p:3')).toEqual({ kind: 'docx', type: 'paragraph', index: 3, raw: 'p:3' });
    expect(pptxShapeAnchor(2, '7', { row: 1, column: 2 })).toBe('slide:2/shape:7/table:R1C2');
    expect(parseDocumentAnchor('slide:2/shape:7/table:R1C2')).toMatchObject({ kind: 'pptx', slide: 2, shapeId: '7', tableCell: { row: 1, column: 2 } });
    expect(xlsxCellAnchor('My Sheet', 'b2')).toBe("'My Sheet'!B2");
    expect(parseDocumentAnchor("'My Sheet'!B2")).toMatchObject({ kind: 'xlsx', sheet: 'My Sheet', cell: 'B2' });
    expect(parseDocumentAnchor('page:9')).toMatchObject({ kind: 'pdf', page: 9 });
    expect(parseDocumentAnchor('not-an-anchor')).toBeUndefined();
  });

  it('shares viewer anchors and normalizes equivalent paths', () => {
    expect(sameDocumentPath('C:\\work\\a.docx', 'a.docx')).toBe(true);
    documentViewerStore.show('docs/report.docx', 'p:3', 'rev1');
    expect(documentViewerStore.getSnapshot()).toMatchObject({ path: 'docs/report.docx', anchor: 'p:3', revision: 'rev1' });
    documentViewerStore.clear();
    expect(documentViewerStore.getSnapshot().path).toBeUndefined();
  });

  it('exposes the default page setup used when sectPr is absent', () => {
    expect(DEFAULT_WORD_PAGE.columns).toBe(1);
    expect(paginateWordDocument({ kind: 'document', blocks: [], fonts: [], truncated: false, charCount: 0 })).toHaveLength(1);
  });
});
