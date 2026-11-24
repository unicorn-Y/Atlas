import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import * as XLSX from 'xlsx';
import { ExcelBody } from './ExcelBody';
import { convertExcel, excelFormat, mapWorkbook, parseExcel } from './convert';
import { convertDelimited, decodeDelimitedText, parseDelimited } from './delimited';
import { ExcelPreviewError } from './error';
import { DEFAULT_EXCEL_LIMITS, columnLetter, rowWindow, type ExcelLimits } from './model';

const LIMITS: ExcelLimits = { maxBytes: 1024 * 1024, maxCells: 10_000, maxRows: 1_000, rowsPerPage: 200 };

describe('delimited parsing', () => {
  it('parses RFC 4180 quotes, doubled quotes, embedded newlines, and empty fields', () => {
    const preview = parseDelimited('a,"b,""c""","d\ne"\n,2,3', 'csv', LIMITS);
    const rows = preview.sheets[0]?.rows ?? [];
    expect(rows[0]?.map((cell) => cell.text)).toEqual(['a', 'b,"c"', 'd\ne']);
    expect(rows[1]?.map((cell) => cell.text)).toEqual(['', '2', '3']);
    expect(preview.formulaCount).toBe(0);
    expect(preview.truncated).toBe(false);
  });

  it('parses TSV and preserves literal field text without type inference', () => {
    const preview = parseDelimited('00123\t2024-01-02\n4.50\tx', 'tsv', LIMITS);
    expect(preview.sheets[0]?.name).toBe('TSV');
    expect(preview.sheets[0]?.rows[0]?.[0]?.text).toBe('00123');
    expect(preview.sheets[0]?.rows[0]?.[0]?.kind).toBe('text');
  });

  it('decodes a UTF-16LE BOM and reports progress from the async converter', async () => {
    const text = 'a,b\r\n1,2\r\n';
    const bytes = new Uint8Array([0xff, 0xfe, ...Array.from(text).flatMap((character) => {
      const code = character.charCodeAt(0);
      return [code & 0xff, code >> 8];
    })]);
    expect(decodeDelimitedText(bytes).encoding).toBe('utf-16le');
    const progress: string[] = [];
    const preview = await convertDelimited(bytes, 'csv', LIMITS, { onProgress: (item) => progress.push(item.phase) });
    expect(preview.sheets[0]?.rows).toHaveLength(2);
    expect(progress[0]).toBe('decode');
    expect(progress).toContain('parse');
  });

  it('truncates beyond the cell budget instead of failing the whole file', () => {
    const preview = parseDelimited('a,b,c\n1,2,3\n4,5,6', 'csv', { ...LIMITS, maxCells: 3 });
    expect(preview.truncated).toBe(true);
    expect(preview.sheets[0]?.truncatedRows).toBeGreaterThan(0);
  });

  it('rejects oversized payloads before parsing', async () => {
    await expect(convertDelimited(new Uint8Array(20), 'csv', { ...LIMITS, maxBytes: 4 }))
      .rejects.toMatchObject({ code: 'tooLarge' });
  });
});

describe('workbook parsing', () => {
  function workbookBytes(): Uint8Array {
    const sheet = XLSX.utils.aoa_to_sheet([
      ['Name', 'Qty', 'Sum', 'When'],
      ['Apple', 3, null, new Date(Date.UTC(2024, 0, 2))],
    ]);
    sheet.C2 = { t: 'n', v: 5, f: 'B2+2', w: '5' };
    const formulaOnly = XLSX.utils.aoa_to_sheet([['x'], [null]]);
    formulaOnly.B2 = { t: 'n', f: 'A1+1' };
    formulaOnly['!ref'] = 'A1:B2';
    const workbook = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(workbook, sheet, 'Data');
    XLSX.utils.book_append_sheet(workbook, formulaOnly, 'Formulas');
    return new Uint8Array(XLSX.write(workbook, { type: 'array', bookType: 'xlsx', cellDates: true }) as ArrayBuffer);
  }

  it('maps values, dates, and formulas without recalculating them', async () => {
    const preview = await convertExcel(workbookBytes(), 'xlsx', LIMITS);
    expect(preview.sheets.map((sheet) => sheet.name)).toEqual(['Data', 'Formulas']);
    const data = preview.sheets[0];
    expect(data?.rows[0]?.map((cell) => cell.text)).toEqual(['Name', 'Qty', 'Sum', 'When']);
    expect(data?.rows[1]?.[1]).toMatchObject({ kind: 'number', formula: false });
    expect(data?.rows[1]?.[2]).toMatchObject({ text: '5', formula: true });
    expect(data?.rows[1]?.[3]?.kind).toBe('date');
    // 显示文本沿用工作簿的日期格式（SheetJS 的 `w`），原始值保留 ISO。
    expect(data?.rows[1]?.[3]?.text.length).toBeGreaterThan(0);
    expect(data?.rows[1]?.[3]?.raw).toContain('2024');
    expect(preview.formulaCount).toBeGreaterThan(0);
  });

  it('enforces file and matrix limits with explicit errors or truncation', async () => {
    await expect(parseExcel(workbookBytes(), 'xlsx', { ...LIMITS, maxBytes: 10 })).rejects.toMatchObject({ code: 'tooLarge' });
    const preview = await parseExcel(workbookBytes(), 'xlsx', { ...LIMITS, maxCells: 4, maxRows: 2 });
    expect(preview.truncated).toBe(true);
    expect(preview.sheets[0]?.rowCount).toBeLessThanOrEqual(2);
  });

  it('detects formats by suffix and rejects unknown ones', () => {
    expect(excelFormat('a.xlsx')).toBe('xlsx');
    expect(excelFormat('A.XLSM')).toBe('xlsm');
    expect(excelFormat('dir/data.CSV')).toBe('csv');
    expect(() => excelFormat('a.json')).toThrow(ExcelPreviewError);
  });

  it('maps an in-memory workbook through the shared mapper and reports missing formula caches', async () => {
    const workbook = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(workbook, XLSX.utils.aoa_to_sheet([[1, 2]]), 'One');
    const preview = await mapWorkbook(workbook, LIMITS);
    expect(preview.sheets[0]?.rows[0]?.map((cell) => cell.text)).toEqual(['1', '2']);
    const pending = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(pending, { '!ref': 'A1:B2', B2: { t: 'n', f: 'A1+1' } } as XLSX.WorkSheet, 'F');
    const missing = await mapWorkbook(pending, LIMITS);
    expect(missing.formulaCount).toBe(1);
    expect(missing.missingFormulaResults).toBe(1);
    expect(missing.sheets[0]?.rows[1]?.[1]?.text).toBe('');
    expect(columnLetter(27)).toBe('AB');
    expect(rowWindow(450, 2, 200)).toEqual({ start: 400, end: 450, page: 2, pageCount: 3 });
    expect(rowWindow(0, 9, 200)).toEqual({ start: 0, end: 0, page: 0, pageCount: 1 });
  });
});

describe('ExcelBody', () => {
  it('explains that text content is not a workbook', () => {
    const html = renderToStaticMarkup(<ExcelBody path="book.xlsx" definition={{
      id: 'document-preview/excel', extensions: ['xlsx'], title: () => '表格', loading: 'bytes',
    }} content={{ kind: 'text', text: 'not bytes' }} />);
    expect(html).toContain('表格预览需要原始字节');
    expect(html).not.toContain('data-excel-preview');
  });

  it('keeps default limits explicit and bounded', () => {
    expect(DEFAULT_EXCEL_LIMITS.maxCells).toBeGreaterThan(10_000);
    expect(DEFAULT_EXCEL_LIMITS.rowsPerPage).toBe(200);
  });
});