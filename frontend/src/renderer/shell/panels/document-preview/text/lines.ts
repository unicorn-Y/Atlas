/**
 * 文本分页与行窗口的纯数学部分。
 *
 * 这一层不碰 DOM、不碰 React，属于“可以直接对着断言”的部分：分页边界、
 * 行号宽度、高亮行窗口都在这里算清楚，TextPreview 只负责画。
 */

/** 一页文本，offset 是 1 起的起始行。 */
export interface TextPage {
  /** 1 起的起始行号。 */
  readonly offset: number;
  /** 该页文本，不含页与页之间的分隔换行。 */
  readonly text: string;
  /** 该页包含的行数；`0` 表示页在文件末尾之外。 */
  readonly lines: number;
}

/** 默认每页行数。 */
export const DEFAULT_PAGE_LINES = 400;

/** 允许的最大每页行数，防止一次渲染过多行。 */
export const MAX_PAGE_LINES = 2000;

/**
 * 归一化每页行数。
 * @param value - 调用方给出的页大小。
 * @returns 1..{@link MAX_PAGE_LINES} 的整数；非法输入退回默认值。
 */
export function clampPageLines(value: number): number {
  if (!Number.isFinite(value) || value < 1) return DEFAULT_PAGE_LINES;
  return Math.min(MAX_PAGE_LINES, Math.floor(value));
}

/**
 * 文本的总行数。
 * @param text - 原始文本；空文本为 0 行，以换行结尾时保留最后一行空行。
 */
export function lineCountOf(text: string): number {
  return text.length === 0 ? 0 : text.split('\n').length;
}

/**
 * 一页的源码行。
 * @param page - 页；`lines: 0` 的页返回空数组（区别于“一行空文本”）。
 */
export function linesOf(page: TextPage): string[] {
  return page.lines === 0 ? [] : page.text.split('\n');
}

/**
 * 把整段文本切成页。
 * @param text - 原始文本。
 * @param pageLines - 每页行数；会被 {@link clampPageLines} 归一化。
 * @returns 按源码顺序排列的页；空文本返回空数组。
 */
export function paginateText(text: string, pageLines: number = DEFAULT_PAGE_LINES): TextPage[] {
  const size = clampPageLines(pageLines);
  if (text.length === 0) return [];
  const lines = text.split('\n');
  const pages: TextPage[] = [];
  for (let index = 0; index < lines.length; index += size) {
    const slice = lines.slice(index, index + size);
    pages.push({ offset: index + 1, text: slice.join('\n'), lines: slice.length });
  }
  return pages;
}

/**
 * 按起始行排序已加载的页。
 * @param pages - 以起始行号为键的页表。
 * @returns 源码顺序的页数组。
 */
export function loadedPages(pages: Readonly<Record<number, TextPage>>): TextPage[] {
  return Object.entries(pages)
    .map(([offset, page]) => ({ ...page, offset: Number(offset) }))
    .sort((left, right) => left.offset - right.offset);
}

/**
 * 已加载前缀的最后一行的行号。
 * @param pages - 已排序的页。
 * @returns 最后一行行号；没有加载任何页时为 0。
 */
export function lastLineLoaded(pages: readonly TextPage[]): number {
  const last = pages.at(-1);
  return last === undefined ? 0 : last.offset + last.lines - 1;
}

/**
 * 把已加载的页拼回文本。
 * @param pages - 已加载的页（任意顺序）。
 * @returns 按源码顺序拼接的文本。
 */
export function textOfPages(pages: readonly TextPage[]): string {
  return loadedPages(Object.fromEntries(pages.map((page) => [page.offset, page]))).map((page) => page.text).join('\n');
}

/**
 * 指定 1 起行号落在第几页（0 起）。
 * @param line - 1 起的行号。
 * @param pageLines - 每页行数。
 */
export function pageIndexForLine(line: number, pageLines: number = DEFAULT_PAGE_LINES): number {
  const size = clampPageLines(pageLines);
  return Math.max(0, Math.floor((Math.max(1, line) - 1) / size));
}

/**
 * 一页的窗口边界。
 * @param totalLines - 总行数。
 * @param pageIndex - 0 起的页号。
 * @param pageLines - 每页行数。
 * @returns 1 起的起始行与页内行数（末尾页可能不足一页）。
 */
export function pageWindow(
  totalLines: number,
  pageIndex: number,
  pageLines: number = DEFAULT_PAGE_LINES,
): { readonly offset: number; readonly lines: number } {
  const size = clampPageLines(pageLines);
  const total = Math.max(0, Math.floor(totalLines));
  const offset = Math.max(0, Math.floor(pageIndex)) * size + 1;
  if (total === 0 || offset > total) return { offset: total + 1, lines: 0 };
  return { offset, lines: Math.min(size, total - offset + 1) };
}

/**
 * 高亮行附近的行窗口。
 * @param totalLines - 总行数。
 * @param anchor - 1 起的锚点行。
 * @param radius - 锚点上下各取多少行。
 * @returns 1 起的首末行（含）；没有行时返回 `{ first: 0, last: 0 }`。
 */
export function lineWindow(
  totalLines: number,
  anchor: number,
  radius = 2,
): { readonly first: number; readonly last: number } {
  const total = Math.max(0, Math.floor(totalLines));
  if (total === 0) return { first: 0, last: 0 };
  const center = Math.min(total, Math.max(1, Math.floor(anchor)));
  const span = Math.max(0, Math.floor(radius));
  return { first: Math.max(1, center - span), last: Math.min(total, center + span) };
}

/**
 * 行号栏需要的字符宽度。
 * @param totalLines - 总行数。
 * @returns 最大行号的十进制位数，至少 1。
 */
export function gutterWidth(totalLines: number): number {
  return Math.max(1, String(Math.max(0, Math.floor(totalLines))).length);
}

/**
 * 行号的补零显示。
 * @param line - 1 起的行号。
 * @param width - 目标宽度。
 */
export function formatLineNumber(line: number, width: number): string {
  return String(line).padStart(Math.max(1, Math.floor(width)), ' ');
}