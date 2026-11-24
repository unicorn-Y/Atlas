import { describe, expect, it } from 'vitest';
import { appendCitation, formatDocumentCitation, MAX_CITATION_SELECTION } from './citation';

describe('document citations', () => {
  it('formats file, PDF page, spreadsheet sheet, and text selections', () => {
    expect(formatDocumentCitation({ kind: 'file', path: 'C:/ws/notes.md' })).toContain('引用自 `C:/ws/notes.md`');
    expect(formatDocumentCitation({ kind: 'pdf-page', path: 'a.pdf', page: 7 })).toContain('第 7 页');
    expect(formatDocumentCitation({ kind: 'excel-sheet', path: 'a.xlsx', sheet: 'Sheet1', rows: [0, 9], columns: [0, 3] }))
      .toContain('工作表「Sheet1」 · 第 1–10 行');
    expect(formatDocumentCitation({ kind: 'office-slide', path: 'a.pptx', page: 2 })).toContain('第 2 张幻灯片');
    const selection = formatDocumentCitation({ kind: 'text-selection', path: 'a.ts', selection: 'const a = 1;\nconst b = 2;' });
    expect(selection).toContain('> const a = 1;');
    expect(selection).toContain('> const b = 2;');
  });

  it('caps huge selections and appends without leading blank lines', () => {
    const citation = formatDocumentCitation({ kind: 'text-selection', path: 'a.txt', selection: 'x'.repeat(MAX_CITATION_SELECTION + 10) });
    expect(citation.length).toBeLessThan(MAX_CITATION_SELECTION + 200);
    expect(appendCitation('   ', { kind: 'file', path: 'a.txt' })).toBe('引用自 `a.txt`（a.txt）');
    expect(appendCitation('hello\n', { kind: 'file', path: 'a.txt' })).toBe('hello\n\n引用自 `a.txt`（a.txt）');
  });
});