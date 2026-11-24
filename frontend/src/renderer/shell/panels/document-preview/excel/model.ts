/**
 * 电子表格的显示模型、资源上限与分页纯函数。
 *
 * 这里刻意不引用 SheetJS 类型：解析器把工作簿转换成这份轻量模型后，
 * Body、分页与单测都不需要加载 xlsx。
 */

/** 解析与预览的资源上限。 */
export interface ExcelLimits {
  /** 源文件最大字节数。 */
  readonly maxBytes: number;
  /** 全工作簿最多保留的单元格数。 */
  readonly maxCells: number;
  /** 单个工作表最多保留的行数。 */
  readonly maxRows: number;
  /** 表格每页显示多少行。 */
  readonly rowsPerPage: number;
}

/** 默认上限：32 MB / 40 万格 / 5 万行 / 每页 200 行。 */
export const DEFAULT_EXCEL_LIMITS: ExcelLimits = {
  maxBytes: 32 * 1024 * 1024,
  maxCells: 400_000,
  maxRows: 50_000,
  rowsPerPage: 200,
};

/** 单元格值类别；只用于展示与对齐，不参与计算。 */
export type ExcelCellKind = 'text' | 'number' | 'date' | 'boolean' | 'error' | 'empty';

/** 一个显示单元格。 */
export interface ExcelCell {
  /** 已格式化的显示文本；公式没有缓存结果时为空字符串。 */
  readonly text: string;
  /** 原始值文本（数字不加千分位、日期用 ISO），用于 title 提示。 */
  readonly raw?: string;
  readonly kind: ExcelCellKind;
  /** 是否来自公式；预览绝不重新计算。 */
  readonly formula: boolean;
}

/** 工作表。 */
export interface ExcelSheet {
  readonly name: string;
  readonly hidden: boolean;
  /** 行优先的显示矩阵。 */
  readonly rows: readonly (readonly ExcelCell[])[];
  /** 解析到的行数（等于 rows.length）。 */
  readonly rowCount: number;
  /** 声明的列数（可能大于每行的实际长度）。 */
  readonly columnCount: number;
  /** 因上限被裁掉的行数。 */
  readonly truncatedRows: number;
  /** 因上限被裁掉的列数。 */
  readonly truncatedColumns: number;
  readonly mergedCells: number;
}

/** 一次工作簿解析结果。 */
export interface ExcelPreview {
  readonly sheets: readonly ExcelSheet[];
  /** 公式单元格总数。 */
  readonly formulaCount: number;
  /** 有公式但没有缓存结果、显示为空的单元格数。 */
  readonly missingFormulaResults: number;
  /** 日期单元格总数。 */
  readonly dateCount: number;
  readonly truncated: boolean;
  /** 明确没有渲染的工作簿特性（合并/图表等提示）。 */
  readonly unsupported: readonly string[];
}

/** 解析进度。 */
export interface ExcelParseProgress {
  readonly phase: 'decode' | 'parse';
  readonly sheet?: string;
  readonly rows: number;
  readonly totalRows: number;
}

/** 空的显示单元格，供超出实际长度的列补齐。 */
export const EMPTY_CELL: ExcelCell = { text: '', kind: 'empty', formula: false };

/**
 * 列号转 Excel 列名。
 * @param index - 0 起的列号。
 * @returns A、B…Z、AA…。
 */
export function columnLetter(index: number): string {
  let value = Math.max(0, Math.floor(index));
  let result = '';
  do {
    result = String.fromCharCode(65 + (value % 26)) + result;
    value = Math.floor(value / 26) - 1;
  } while (value >= 0);
  return result;
}

/** 分页窗口；`end` 是开区间。 */
export interface RowWindow {
  readonly start: number;
  readonly end: number;
  readonly page: number;
  readonly pageCount: number;
}

/**
 * 计算表格的行窗口。
 * @param rowCount - 总行数。
 * @param pageIndex - 0 起的页号。
 * @param rowsPerPage - 每页行数。
 * @returns 夹取后的窗口与总页数。
 */
export function rowWindow(rowCount: number, pageIndex: number, rowsPerPage: number): RowWindow {
  const size = Math.max(1, Math.floor(rowsPerPage));
  const pageCount = Math.max(1, Math.ceil(rowCount / size));
  const page = Math.min(Math.max(0, Math.floor(pageIndex)), pageCount - 1);
  return { start: page * size, end: Math.min(rowCount, (page + 1) * size), page, pageCount };
}

/**
 * 把页号夹到合法范围。
 * @param pageIndex - 目标页号。
 * @param rowCount - 总行数。
 * @param rowsPerPage - 每页行数。
 * @returns 合法页号。
 */
export function clampPage(pageIndex: number, rowCount: number, rowsPerPage: number): number {
  return rowWindow(rowCount, pageIndex, rowsPerPage).page;
}