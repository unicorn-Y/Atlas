import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import {
  canPreviewDocument, documentPreviewRenderer,
} from '../documentPreviewRegistry';
import {
  FILES_PANEL_EXCEL_PREVIEW_ID, FILES_PANEL_OFFICE_PREVIEW_ID, FILES_PANEL_PDF_PREVIEW_ID,
  registerFilesPanelDocumentPreviews,
} from './filesPanelDocuments';

const file = (path: string) => ({ path, content: '', truncated: false, binary: true });

function hostHtml(path: string, onOpenExternal = vi.fn()): string {
  const definition = documentPreviewRenderer(path);
  expect(definition).toBeDefined();
  if (definition === undefined) return '';
  return renderToStaticMarkup(<definition.renderer file={file(path)} workspace="C:/ws"
    fallback={<p>phase-one fallback</p>} onOpenExternal={onOpenExternal} />);
}

describe('FilesPanel native document wiring', () => {
  it('overrides the phase-one entries for pdf, spreadsheet, and office suffixes', () => {
    const release = registerFilesPanelDocumentPreviews();
    try {
      expect(documentPreviewRenderer('report.PDF')?.id).toBe(FILES_PANEL_PDF_PREVIEW_ID);
      expect(documentPreviewRenderer('book.xlsx')?.id).toBe(FILES_PANEL_EXCEL_PREVIEW_ID);
      expect(documentPreviewRenderer('data.csv')?.id).toBe(FILES_PANEL_EXCEL_PREVIEW_ID);
      expect(documentPreviewRenderer('letter.docx')?.id).toBe(FILES_PANEL_OFFICE_PREVIEW_ID);
      expect(documentPreviewRenderer('slides.pptx')?.id).toBe(FILES_PANEL_OFFICE_PREVIEW_ID);
      expect(canPreviewDocument('report.pdf')).toBe(true);
    } finally {
      release();
    }
    expect(documentPreviewRenderer('report.pdf')?.id).toBe('pdf');
    expect(documentPreviewRenderer('book.xlsx')?.id).toBe('office');
  });

  it('reference-counts registrations so two panels share one host renderer', () => {
    const first = registerFilesPanelDocumentPreviews();
    const second = registerFilesPanelDocumentPreviews();
    first();
    expect(documentPreviewRenderer('report.pdf')?.id).toBe(FILES_PANEL_PDF_PREVIEW_ID);
    second();
    expect(documentPreviewRenderer('report.pdf')?.id).toBe('pdf');
  });

  it('starts in an explicit byte-loading state for native formats', () => {
    const release = registerFilesPanelDocumentPreviews();
    try {
      const html = hostHtml('report.pdf');
      expect(html).toContain('正在读取文件');
    } finally {
      release();
    }
  });

  it('degrades legacy .doc to the isolated preview iframe with an external-open action', () => {
    const release = registerFilesPanelDocumentPreviews();
    try {
      const html = hostHtml('legacy.doc');
      expect(html).toContain('data-office-legacy-fallback');
      expect(html).toContain('隔离预览');
      expect(html).toContain('用外部程序打开');
      expect(html).toContain('<iframe');
    } finally {
      release();
    }
  });
});