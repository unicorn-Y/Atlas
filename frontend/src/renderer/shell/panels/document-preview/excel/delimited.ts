/**
 * CSV / TSV 解析：RFC 4180 引号、UTF-8 / UTF-16 BOM，字段一律按文本保留。
 *
 * 不做类型推断（`00123` 不会变成数字、日期不会变成 Date），因为预览的目标
 * 是“看到文件里写的值”。大文件按行分块让出事件循环，并支持取消与进度。
 */
import { ExcelPreviewError } from './error';
import {
  EMPTY_CELL, type ExcelCell, type ExcelLimits, type ExcelParseProgress, type ExcelPreview, type ExcelSheet,
} from './model';

export type DelimitedFormat = 'csv' | 'tsv';

/** 单行最多保留的列数，防御畸形文件。 */
const MAX_COLUMNS = 4_096;

/** 每解析多少行让出一次事件循环。 */
const YIELD_ROWS = 512;

/** 解码结果与被识别的编码。 */
export interface DecodedDelimited {
  readonly text: string;
  readonly encoding: 'utf-8' | 'utf-16le' | 'utf-16be';
}

/**
 * 按 BOM 选择编码解码 CSV/TSV。
 * @param bytes - 完整文件字节。
 * @returns 文本与编码；非法编码抛 {@link ExcelPreviewError}。
 */
export function decodeDelimitedText(bytes: Uint8Array): DecodedDelimited {
  const encoding = bytes[0] === 0xff && bytes[1] === 0xfe ? 'utf-16le'
    : bytes[0] === 0xfe && bytes[1] === 0xff ? 'utf-16be'
      : 'utf-8';
  try {
    const decoder = new TextDecoder(encoding, { fatal: encoding !== 'utf-8' });
    let text = decoder.decode(bytes);
    if (text.startsWith('\uFEFF')) text = text.slice(1);
    return { text, encoding };
  } catch (error) {
    throw new ExcelPreviewError('encoding', { cause: error });
  }
}

/** 同步生成器：逐条产出逻辑行（支持引号内换行）。 */
function* delimitedRecords(text: string, delimiter: string): Generator<readonly string[]> {
  let row: string[] = [];
  let field = '';
  let quoted = false;
  let index = 0;
  while (index < text.length) {
    const character = text[index];
    if (quoted) {
      if (character === '"') {
        if (text[index + 1] === '"') { field += '"'; index += 2; }
        else { quoted = false; index += 1; }
      } else { field += character; index += 1; }
      continue;
    }
    if (character === '"' && field.length === 0) { quoted = true; index += 1; continue; }
    if (character === delimiter) { row.push(field); field = ''; index += 1; continue; }
    if (character === '\r' || character === '\n') {
      if (character === '\r' && text[index + 1] === '\n') index += 1;
      row.push(field);
      yield row;
      row = [];
      field = '';
      index += 1;
      continue;
    }
    field += character;
    index += 1;
  }
  if (field.length > 0 || row.length > 0) { row.push(field); yield row; }
}

/** 把一行文本转成显示单元格；不做类型判断。 */
function textCells(values: readonly string[]): ExcelCell[] {
  return values.map((value) => value.length === 0
    ? EMPTY_CELL
    : { text: value, kind: 'text' as const, formula: false });
}

/** 行窗口累积器：同时执行单元格上限与取消检查。 */
class DelimitedAccumulator {
  readonly rows: ExcelCell[][] = [];
  columnCount = 0;
  truncatedRows = 0;
  truncatedColumns = 0;
  private cells = 0;

  constructor(private readonly limits: ExcelLimits) {}

  /** @returns 是否还能继续接收下一行。 */
  push(values: readonly string[]): boolean {
    if (this.rows.length >= this.limits.maxRows) { this.truncatedRows += 1; return false; }
    const visible = values.length > MAX_COLUMNS ? values.slice(0, MAX_COLUMNS) : values;
    if (values.length > MAX_COLUMNS) this.truncatedColumns = Math.max(this.truncatedColumns, values.length - MAX_COLUMNS);
    const width = Math.max(1, visible.length);
    if (this.cells + width > this.limits.maxCells) { this.truncatedRows += 1; return false; }
    this.cells += width;
    this.columnCount = Math.max(this.columnCount, visible.length);
    this.rows.push(textCells(visible));
    return true;
  }
}

function previewOf(accumulator: DelimitedAccumulator, name: string): ExcelPreview {
  const sheet: ExcelSheet = {
    name,
    hidden: false,
    rows: accumulator.rows,
    rowCount: accumulator.rows.length,
    columnCount: Math.max(1, accumulator.columnCount),
    truncatedRows: accumulator.truncatedRows,
    truncatedColumns: accumulator.truncatedColumns,
    mergedCells: 0,
  };
  return {
    sheets: [sheet],
    formulaCount: 0,
    missingFormulaResults: 0,
    dateCount: 0,
    truncated: accumulator.truncatedRows > 0 || accumulator.truncatedColumns > 0,
    unsupported: [],
  };
}

/**
 * 同步解析 CSV/TSV（供小文件与单测）。
 * @param text - 已解码文本。
 * @param format - `csv` 或 `tsv`。
 * @param limits - 资源上限。
 * @returns 单工作表预览。
 */
export function parseDelimited(text: string, format: DelimitedFormat, limits: ExcelLimits): ExcelPreview {
  const accumulator = new DelimitedAccumulator(limits);
  for (const values of delimitedRecords(text, format === 'csv' ? ',' : '\t')) {
    if (!accumulator.push(values)) break;
  }
  return previewOf(accumulator, format.toUpperCase());
}

/**
 * 异步解析 CSV/TSV：按行分块让出事件循环，支持进度与取消。
 * @param bytes - 完整文件字节。
 * @param format - `csv` 或 `tsv`。
 * @param limits - 资源上限。
 * @param options - 中止信号与进度回调。
 * @returns 单工作表预览。
 */
export async function convertDelimited(
  bytes: Uint8Array,
  format: DelimitedFormat,
  limits: ExcelLimits,
  options: { readonly signal?: AbortSignal; readonly onProgress?: (progress: ExcelParseProgress) => void } = {},
): Promise<ExcelPreview> {
  if (bytes.byteLength > limits.maxBytes) throw new ExcelPreviewError('tooLarge');
  const { signal, onProgress } = options;
  signal?.throwIfAborted();
  onProgress?.({ phase: 'decode', rows: 0, totalRows: 0 });
  const { text } = decodeDelimitedText(bytes);
  // 引号内换行会让行数估计偏大，但只用于进度条，不参与解析结果。
  let approximateRows = 1;
  for (let index = text.indexOf('\n'); index !== -1; index = text.indexOf('\n', index + 1)) approximateRows += 1;
  const accumulator = new DelimitedAccumulator(limits);
  let processed = 0;
  try {
    for (const values of delimitedRecords(text, format === 'csv' ? ',' : '\t')) {
      if (!accumulator.push(values)) break;
      processed += 1;
      if (processed % YIELD_ROWS === 0) {
        signal?.throwIfAborted();
        await new Promise<void>((resolve) => { setTimeout(resolve, 0); });
        onProgress?.({ phase: 'parse', rows: processed, totalRows: approximateRows });
      }
    }
  } catch (error) {
    if (signal?.aborted === true || (error instanceof DOMException && error.name === 'AbortError')) {
      throw new ExcelPreviewError('cancelled', { cause: error });
    }
    throw error;
  }
  signal?.throwIfAborted();
  onProgress?.({ phase: 'parse', rows: processed, totalRows: approximateRows });
  return previewOf(accumulator, format.toUpperCase());
}