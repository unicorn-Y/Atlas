/**
 * 文档锚点语法：让 Agent、查看器面板和预览器引用同一位置。
 *
 * 语法与 ZCode office-runtime 对齐，但保持无依赖的纯字符串实现：
 * - Word：`p:12`（第 12 个段落）、`t:3`（第 3 张表格）；
 * - PowerPoint：`slide:4`、`slide:4/shape:17`、`slide:4/shape:17/table:R2C3`；
 * - Excel：`Sheet1!A1`（工作表名按 OOXML 规则单引号转义）；
 * - PDF：`page:7`。
 *
 * 锚点只描述位置，不携带文件路径；调用方负责把 path + anchor 一起传递。
 */

export type DocumentAnchorKind = 'docx' | 'pptx' | 'xlsx' | 'pdf';

/** 解析后的锚点；不同文档类型只填充自己的字段。 */
export type ParsedDocumentAnchor =
  | { readonly kind: 'docx'; readonly type: 'paragraph' | 'table'; readonly index: number; readonly raw: string }
  | { readonly kind: 'pptx'; readonly type: 'slide'; readonly slide: number; readonly shapeId?: string; readonly tableCell?: { readonly row: number; readonly column: number }; readonly raw: string }
  | { readonly kind: 'xlsx'; readonly type: 'cell'; readonly sheet: string; readonly cell: string; readonly raw: string }
  | { readonly kind: 'pdf'; readonly type: 'page'; readonly page: number; readonly raw: string };

/** 去掉可选的 `docx:` / `pptx:` 等前缀。 */
function stripKindPrefix(raw: string): string {
  return raw.trim().replace(/^(?:docx|pptx|xlsx|pdf)\s*(?:[:/]\s*|\s+)/i, '');
}

/** 把 1 起的段号格式化成 Word 段落锚点。 */
export function docxParagraphAnchor(index: number): string {
  return `p:${Math.max(1, Math.trunc(index))}`;
}

/** 把 1 起的表号格式化成 Word 表格锚点。 */
export function docxTableAnchor(index: number): string {
  return `t:${Math.max(1, Math.trunc(index))}`;
}

/** 把 1 起的页号格式化成 PPT 幻灯片锚点。 */
export function pptxSlideAnchor(slide: number): string {
  return `slide:${Math.max(1, Math.trunc(slide))}`;
}

/** 把幻灯片、元素 id 与可选表格单元格格式化成 PPT 锚点。 */
export function pptxShapeAnchor(slide: number, shapeId: string, cell?: { readonly row: number; readonly column: number }): string {
  const base = `${pptxSlideAnchor(slide)}/shape:${shapeId}`;
  return cell === undefined ? base : `${base}/table:R${cell.row}C${cell.column}`;
}

/** 把 1 起的页号格式化成 PDF 页锚点。 */
export function pdfPageAnchor(page: number): string {
  return `page:${Math.max(1, Math.trunc(page))}`;
}

/** 工作表名里只有字母数字下划线时保持裸名，否则按 Excel 规则加单引号。 */
export function xlsxCellAnchor(sheet: string, cell: string): string {
  const bare = /^[A-Za-z0-9_\u4e00-\u9fff]+$/.test(sheet);
  const name = bare ? sheet : `'${sheet.replaceAll("'", "''")}'`;
  return `${name}!${cell.toUpperCase()}`;
}

/**
 * 解析一个锚点。
 * @param raw - 锚点文本（可带文档类型前缀）。
 * @returns 解析结果；格式不受支持时返回 undefined。
 */
export function parseDocumentAnchor(raw: string): ParsedDocumentAnchor | undefined {
  const text = stripKindPrefix(raw);
  if (text.length === 0) return undefined;

  const paragraph = /^p:(\d+)$/i.exec(text);
  if (paragraph !== null) {
    const index = Number(paragraph[1]);
    return index > 0 ? { kind: 'docx', type: 'paragraph', index, raw: text } : undefined;
  }
  const table = /^t:(\d+)$/i.exec(text);
  if (table !== null) {
    const index = Number(table[1]);
    return index > 0 ? { kind: 'docx', type: 'table', index, raw: text } : undefined;
  }

  const slide = /^slide:(\d+)(?:\/shape:([^/]+))?(?:\/table:R(\d+)C(\d+))?$/i.exec(text);
  if (slide !== null) {
    const number = Number(slide[1]);
    if (!(number > 0)) return undefined;
    const cell = slide[3] !== undefined && slide[4] !== undefined
      ? { row: Number(slide[3]), column: Number(slide[4]) }
      : undefined;
    if (cell !== undefined && (!(cell.row > 0) || !(cell.column > 0))) return undefined;
    return { kind: 'pptx', type: 'slide', slide: number, shapeId: slide[2], tableCell: cell, raw: text };
  }

  const page = /^page:(\d+)$/i.exec(text);
  if (page !== null) {
    const number = Number(page[1]);
    return number > 0 ? { kind: 'pdf', type: 'page', page: number, raw: text } : undefined;
  }

  // Sheet!A1，工作表名可含单引号转义与空白。
  const cell = /^(?:'((?:[^']|'')+)'|([^!]+))!([A-Za-z]{1,3}[1-9]\d{0,6})$/.exec(text);
  if (cell !== null) {
    const sheet = (cell[1] ?? cell[2] ?? '').replaceAll("''", "'");
    return sheet.length === 0 ? undefined : { kind: 'xlsx', type: 'cell', sheet, cell: cell[3].toUpperCase(), raw: text };
  }
  return undefined;
}

/** 文档后缀到锚点类型的映射；未知后缀返回 undefined。 */
export function anchorKindForPath(path: string): DocumentAnchorKind | undefined {
  const suffix = path.replaceAll('\\', '/').split('/').at(-1)?.split('.').at(-1)?.toLowerCase();
  if (suffix === 'docx') return 'docx';
  if (suffix === 'pptx') return 'pptx';
  if (suffix === 'xlsx' || suffix === 'xlsm') return 'xlsx';
  if (suffix === 'pdf') return 'pdf';
  return undefined;
}

/**
 * 判断锚点是否属于给定文档类型。
 * @param kind - 文档类型。
 * @param raw - 锚点文本。
 */
export function isAnchorOfKind(kind: DocumentAnchorKind, raw: string): boolean {
  return parseDocumentAnchor(raw)?.kind === kind;
}
