/**
 * 工作簿解析：xlsx / xlsm 交给维护中的 ExcelJS（替换存在 Prototype Pollution /
 * ReDoS 历史漏洞且已停更的 SheetJS 0.18.5）；csv / tsv 走本包自带解析器。
 *
 * ExcelJS 只读缓存值，不重新计算公式；日期与数字保留格式文本，同时提供原始值
 * 供 title 提示。超过上限的表格裁剪而不是整份失败，并明确报告裁掉了多少。
 * 旧二进制格式（xls / xlsb）与 ODS 不再由前端解析，交由宿主外部程序打开。
 */
import ExcelJS from 'exceljs';
import { ExcelPreviewError } from './error';
import { convertDelimited, type DelimitedFormat } from './delimited';
import {
  EMPTY_CELL, type ExcelCell, type ExcelLimits, type ExcelParseProgress, type ExcelPreview, type ExcelSheet,
} from './model';

/** 预览认可的后缀。 */
export type ExcelFormat = 'xlsx' | 'xls' | 'xlsm' | 'xlsb' | 'ods' | 'csv' | 'tsv';

/** ExcelJS 可安全解析的 OOXML 工作簿格式。 */
const EXCELJS_FORMATS: readonly ExcelFormat[] = ['xlsx', 'xlsm'];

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

interface CellStats { formula: number; date: number; missing: number }

function formulaError(result: unknown): boolean {
  return Boolean(result) && typeof result === 'object' && 'error' in (result as Record<string, unknown>);
}

function cellFromValue(value: unknown, text: string, formula: boolean, stats: CellStats): ExcelCell {
  if (value instanceof Date) {
    stats.date += 1;
    const iso = isoDate(value);
    return { text: text || iso, raw: iso, kind: 'date', formula };
  }
  if (typeof value === 'number') {
    return { text: text || String(value), raw: String(value), kind: 'number', formula };
  }
  if (typeof value === 'boolean') {
    return { text: text || (value ? 'TRUE' : 'FALSE'), raw: value ? 'TRUE' : 'FALSE', kind: 'boolean', formula };
  }
  if (formulaError(value)) {
    return { text: text || String((value as Record<string, unknown>).error ?? '#VALUE!'), kind: 'error', formula };
  }
  if (value === undefined || value === null) return { text: '', kind: 'empty', formula };
  const raw = typeof value === 'string' ? value : text || String(value);
  return { text: text || raw, raw, kind: (text || raw).length === 0 ? 'empty' : 'text', formula };
}

/** ExcelJS 单元格 → 显示单元格。 */
function displayCell(cell: ExcelJS.Cell | undefined, stats: CellStats): ExcelCell {
  if (!cell) return EMPTY_CELL;
  const formula = typeof cell.formula === 'string' && cell.formula.length > 0;
  if (formula) stats.formula += 1;
  const formatted = typeof cell.text === 'string' ? cell.text : '';
  if (formula) {
    const result = cell.result;
    if (result === undefined || result === null || formulaError(result)) {
      stats.missing += 1;
      const errorText = formulaError(result) ? String((result as unknown as Record<string, unknown>).error ?? '') : '';
      return errorText ? { text: errorText, kind: 'error', formula: true } : { text: '', kind: 'empty', formula: true };
    }
    return cellFromValue(result, formatted, true, stats);
  }
  switch (cell.type) {
    case ExcelJS.ValueType.Null:
    case ExcelJS.ValueType.Merge:
      return EMPTY_CELL;
    case ExcelJS.ValueType.Date:
      return cellFromValue(cell.value, formatted, false, stats);
    case ExcelJS.ValueType.Number:
      return cellFromValue(cell.value, formatted, false, stats);
    case ExcelJS.ValueType.Boolean:
      return cellFromValue(cell.value, formatted, false, stats);
    case ExcelJS.ValueType.Error: {
      const error = cell.value as { error?: string } | undefined;
      return { text: formatted || String(error?.error ?? '#VALUE!'), kind: 'error', formula: false };
    }
    case ExcelJS.ValueType.Hyperlink: {
      const hyperlink = cell.value as { text?: string; hyperlink?: string } | undefined;
      const value = hyperlink?.text ?? hyperlink?.hyperlink ?? '';
      return cellFromValue(value, formatted || String(value), false, stats);
    }
    case ExcelJS.ValueType.RichText:
    case ExcelJS.ValueType.SharedString:
    case ExcelJS.ValueType.String:
    default:
      return cellFromValue(typeof cell.value === 'string' ? cell.value : formatted, formatted, false, stats);
  }
}

/**
 * 解析 ExcelJS 工作簿（供测试直接构造 WorkBook）。
 * @param workbook - 已读取的工作簿。
 * @param limits - 资源上限。
 * @param options - 中止信号与进度回调。
 * @returns 预览模型。
 */
export async function mapWorkbook(
  workbook: ExcelJS.Workbook,
  limits: ExcelLimits,
  options: { readonly signal?: AbortSignal; readonly onProgress?: (progress: ExcelParseProgress) => void } = {},
): Promise<ExcelPreview> {
  const { signal, onProgress } = options;
  const stats: CellStats = { formula: 0, date: 0, missing: 0 };
  let truncated = false;
  const sheets: ExcelSheet[] = [];
  for (const worksheet of workbook.worksheets) {
    signal?.throwIfAborted();
    const name = worksheet.name;
    const declaredRows = worksheet.rowCount;
    const declaredColumns = Math.max(1, worksheet.columnCount);
    const rowLimit = Math.min(declaredRows, limits.maxRows);
    const scanColumns = Math.min(declaredColumns, MAX_COLUMNS);
    const rows: ExcelCell[][] = [];
    let columnCount = 0;
    let cells = 0;
    for (let r = 1; r <= rowLimit; r += 1) {
      const row = worksheet.getRow(r);
      const sparse: ExcelCell[] = [];
      let lastFilled = -1;
      for (let c = 1; c <= scanColumns; c += 1) {
        const cell = row.getCell(c);
        if (cell.type === ExcelJS.ValueType.Null && !cell.formula && !cell.value) continue;
        const mapped = displayCell(cell, stats);
        sparse[c - 1] = mapped;
        if (mapped.kind !== 'empty' || mapped.formula) lastFilled = c - 1;
      }
      const width = Math.max(1, lastFilled + 1);
      if (cells + width > limits.maxCells) { truncated = true; break; }
      cells += width;
      if (lastFilled >= 0) columnCount = Math.max(columnCount, lastFilled + 1);
      const dense = Array.from({ length: width }, (_, index) => sparse[index] ?? EMPTY_CELL);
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
    const merges = worksheet.model?.merges;
    sheets.push({
      name,
      hidden: worksheet.state !== 'visible',
      rows,
      rowCount: rows.length,
      columnCount: Math.max(1, columnCount),
      truncatedRows,
      truncatedColumns,
      mergedCells: Array.isArray(merges) ? merges.length : 0,
    });
  }
  signal?.throwIfAborted();
  onProgress?.({ phase: 'parse', rows: 0, totalRows: 0 });
  return {
    sheets,
    formulaCount: stats.formula,
    missingFormulaResults: stats.missing,
    dateCount: stats.date,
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
  if (!EXCELJS_FORMATS.includes(format)) throw new ExcelPreviewError('invalid');
  const workbook = new ExcelJS.Workbook();
  try {
    // ExcelJS 的 load 接口声明为 Buffer；运行时 JSZip 直接接受 Uint8Array，无需 Node Buffer。
    await workbook.xlsx.load(bytes as unknown as Parameters<typeof workbook.xlsx.load>[0]);
  } catch (error) {
    throw new ExcelPreviewError('invalid', { cause: error });
  }
  if (workbook.worksheets.length === 0) throw new ExcelPreviewError('invalid');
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