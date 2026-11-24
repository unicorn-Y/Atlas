/**
 * 工作簿解析：xlsx / xls / xlsm / xlsb / ods 交给 SheetJS，csv / tsv 走本包
 * 自带解析器。
 *
 * 只读缓存值，不重新计算公式；日期与数字保留格式文本，同时提供原始值供
 * title 提示。超过上限的表格裁剪而不是整份失败，并明确报告裁掉了多少。
 */
import { read, utils, type CellObject, type WorkBook } from 'xlsx';
import { ExcelPreviewError } from './error';
import { convertDelimited, type DelimitedFormat } from './delimited';
import {
  EMPTY_CELL, type ExcelCell, type ExcelLimits, type ExcelParseProgress, type ExcelPreview, type ExcelSheet,
} from './model';

/** 预览认可的后缀。 */
export type ExcelFormat = 'xlsx' | 'xls' | 'xlsm' | 'xlsb' | 'ods' | 'csv' | 'tsv';

/** 单个工作表最多扫描的列数；Excel 理论上限 16384，预览不做全量展开。 */
const MAX_COLUMNS = 512;

/** 每解析多少行让出一次事件循环。 */
const YIELD_ROWS = 200;

/**
 * 从后缀解析出格式。
 * @param path - 文件路径或文件名。
 * @returns 认可的后缀。
 * @throws 不在认可列表时抛 {@link ExcelPreviewError}（`invalid`）。
 */
export function excelFormat(path: string): ExcelFormat {
  const suffix = path.replaceAll('\\', '/').split('/').at(-1)?.split('.').at(-1)?.toLowerCase() ?? '';
  if (suffix === 'xlsx' || suffix === 'xls' || suffix === 'xlsm' || suffix === 'xlsb' || suffix === 'ods'
    || suffix === 'csv' || suffix === 'tsv') return suffix;
  throw new ExcelPreviewError('invalid');
}

/** 让出事件循环，让进度条/取消按钮能响应。 */
const tick = (): Promise<void> => new Promise((resolve) => { setTimeout(resolve, 0); });

function isoDate(value: Date): string {
  if (!Number.isFinite(value.getTime())) return '';
  const iso = value.toISOString();
  return iso.endsWith('T00:00:00.000Z') ? iso.slice(0, 10) : iso.replace('T', ' ').slice(0, 19);
}

/** SheetJS 单元格 → 显示单元格。 */
function displayCell(raw: CellObject | undefined, stats: { formula: number; date: number; missing: number }): ExcelCell {
  if (raw === undefined) return EMPTY_CELL;
  const formula = typeof raw.f === 'string' && raw.f.length > 0;
  if (formula) stats.formula += 1;
  if (raw.t === 'd' || raw.v instanceof Date) {
    stats.date += 1;
    const date = raw.v instanceof Date ? raw.v : new Date(String(raw.v));
    const text = typeof raw.w === 'string' && raw.w.length > 0 ? raw.w : isoDate(date);
    return { text, raw: isoDate(date), kind: 'date', formula };
  }
  if (raw.t === 'n' || typeof raw.v === 'number') {
    if (formula && raw.v === undefined) {
      stats.missing += 1;
      return { text: '', kind: 'empty', formula };
    }
    const text = typeof raw.w === 'string' && raw.w.length > 0 ? raw.w : String(raw.v ?? '');
    return { text, raw: String(raw.v ?? ''), kind: 'number', formula };
  }
  if (raw.t === 'b' || typeof raw.v === 'boolean') {
    const text = typeof raw.w === 'string' && raw.w.length > 0 ? raw.w : raw.v === true ? 'TRUE' : 'FALSE';
    return { text, raw: raw.v === true ? 'TRUE' : 'FALSE', kind: 'boolean', formula };
  }
  if (raw.t === 'e') {
    const text = typeof raw.w === 'string' && raw.w.length > 0 ? raw.w : String(raw.v ?? '#VALUE!');
    return { text, kind: 'error', formula };
  }
  if (formula && raw.v === undefined) {
    stats.missing += 1;
    return { text: '', kind: 'empty', formula };
  }
  const text = typeof raw.w === 'string' && raw.w.length > 0 ? raw.w : String(raw.v ?? '');
  return { text, raw: raw.v === undefined ? undefined : String(raw.v), kind: text.length === 0 ? 'empty' : 'text', formula };
}

function sheetHidden(workbook: WorkBook, index: number): boolean {
  const record = workbook.Workbook?.Sheets?.[index];
  return record !== undefined && record.Hidden !== undefined && record.Hidden !== 0;
}

/**
 * 解析 SheetJS 工作簿（供测试直接构造 WorkBook）。
 * @param workbook - 已读取的工作簿。
 * @param limits - 资源上限。
 * @param options - 中止信号与进度回调。
 * @returns 预览模型。
 */
export async function mapWorkbook(
  workbook: WorkBook,
  limits: ExcelLimits,
  options: { readonly signal?: AbortSignal; readonly onProgress?: (progress: ExcelParseProgress) => void } = {},
): Promise<ExcelPreview> {
  const { signal, onProgress } = options;
  let formulaCount = 0;
  let dateCount = 0;
  let missingFormulaResults = 0;
  const stats = { formula: 0, date: 0, missing: 0 };
  let truncated = false;
  const sheets: ExcelSheet[] = [];
  for (const name of workbook.SheetNames) {
    signal?.throwIfAborted();
    const source = workbook.Sheets[name];
    if (source === undefined) continue;
    const declaredRange = source['!ref'] !== undefined ? utils.decode_range(source['!ref']) : undefined;
    const declaredRows = declaredRange === undefined ? 0 : declaredRange.e.r + 1;
    const declaredColumns = declaredRange === undefined ? 1 : declaredRange.e.c + 1;
    const rowLimit = Math.min(declaredRows, limits.maxRows);
    const scanColumns = Math.min(declaredColumns, MAX_COLUMNS);
    const rows: ExcelCell[][] = [];
    let columnCount = 0;
    let cells = 0;
    for (let r = 0; r < rowLimit; r += 1) {
      const sparse: ExcelCell[] = [];
      let lastFilled = -1;
      for (let c = 0; c < scanColumns; c += 1) {
        const raw = source[utils.encode_cell({ r, c })] as CellObject | undefined;
        if (raw === undefined) continue;
        const cell = displayCell(raw, stats);
        sparse[c] = cell;
        lastFilled = c;
      }
      const width = Math.max(1, lastFilled + 1);
      if (cells + width > limits.maxCells) break;
      cells += width;
      if (lastFilled >= 0) columnCount = Math.max(columnCount, lastFilled + 1);
      const dense = Array.from({ length: width }, (_, c) => sparse[c] ?? EMPTY_CELL);
      rows.push(dense);
      if (r % YIELD_ROWS === 0) {
        signal?.throwIfAborted();
        onProgress?.({ phase: 'parse', sheet: name, rows: rows.length, totalRows: rowLimit });
        await tick();
      }
    }
    const truncatedRows = Math.max(0, declaredRows - rows.length);
    const truncatedColumns = Math.max(0, declaredColumns - scanColumns);
    if (truncatedRows > 0 || truncatedColumns > 0) truncated = true;
    sheets.push({
      name,
      hidden: sheetHidden(workbook, workbook.SheetNames.indexOf(name)),
      rows,
      rowCount: rows.length,
      columnCount: Math.max(1, columnCount),
      truncatedRows,
      truncatedColumns,
      mergedCells: source['!merges']?.length ?? 0,
    });
  }
  signal?.throwIfAborted();
  onProgress?.({ phase: 'parse', rows: 0, totalRows: 0 });
  formulaCount = stats.formula;
  dateCount = stats.date;
  missingFormulaResults = stats.missing;
  return {
    sheets,
    formulaCount,
    missingFormulaResults,
    dateCount,
    truncated,
    unsupported: [],
  };
}

/**
 * 解析工作簿字节。
 * @param bytes - 完整文件字节。
 * @param format - 后缀决定的格式。
 * @param limits - 资源上限。
 * @param options - 中止信号与进度回调。
 * @returns 预览模型。
 */
export async function parseExcel(
  bytes: Uint8Array,
  format: ExcelFormat,
  limits: ExcelLimits,
  options: { readonly signal?: AbortSignal; readonly onProgress?: (progress: ExcelParseProgress) => void } = {},
): Promise<ExcelPreview> {
  options.signal?.throwIfAborted();
  if (bytes.byteLength > limits.maxBytes) throw new ExcelPreviewError('tooLarge');
  if (format === 'csv' || format === 'tsv') return convertDelimited(bytes, format as DelimitedFormat, limits, options);
  let workbook: WorkBook;
  try {
    workbook = read(bytes, {
      type: 'array',
      cellDates: true,
      cellFormula: true,
      cellNF: true,
      cellText: true,
      cellStyles: false,
      sheetStubs: true,
      dense: false,
    });
  } catch (error) {
    throw new ExcelPreviewError('invalid', { cause: error });
  }
  if (workbook.SheetNames.length === 0) throw new ExcelPreviewError('invalid');
  return mapWorkbook(workbook, limits, options);
}

/**
 * 统一入口：按格式选择解析器。
 * @param bytes - 完整文件字节。
 * @param format - 后缀决定的格式。
 * @param limits - 资源上限。
 * @param options - 中止信号与进度回调。
 * @returns 预览模型。
 */
export function convertExcel(
  bytes: Uint8Array,
  format: ExcelFormat,
  limits: ExcelLimits,
  options: { readonly signal?: AbortSignal; readonly onProgress?: (progress: ExcelParseProgress) => void } = {},
): Promise<ExcelPreview> {
  return parseExcel(bytes, format, limits, options);
}