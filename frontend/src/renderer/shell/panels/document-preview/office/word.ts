/**
 * Word 纸张版式模型：页面尺寸、页边距、分栏与近似分页。
 *
 * 我们不在前端实现完整的 Word 排版引擎（那需要字体度量、浮动对象与表格
 * 断行引擎）。这里做的是“可读的纸张版式”渐进增强：
 * - 从 `w:sectPr` 读取真实纸张尺寸、页边距与栏数；
 * - 从 `w:styles.xml` 读取样式继承后的字号、粗斜体、颜色、对齐与间距；
 * - 以 96 dpi + 平均字符宽度估算每栏行数与块高度，生成分页/分栏；
 * - 估算结果只用于分页断点，页面上仍按真实 DOM 文本渲染，允许轻微溢出。
 *
 * 极限：浮图/文本框、复杂表格跨页、精确字体度量不在估算范围内；这些内容
 * 会在页面上继续渲染，只是分页断点可能提前或延后。所有函数都是纯函数，便于
 * 单元测试与复用。
 */
import type { OfficeBlock, OfficeParagraphFormat, OfficeTextDocument } from './extract';

/** Word 页面设置，长度单位是 twip（1/20 pt，1440 twip = 1 inch）。 */
export interface OfficePageSetup {
  readonly widthTwips: number;
  readonly heightTwips: number;
  readonly marginTopTwips: number;
  readonly marginRightTwips: number;
  readonly marginBottomTwips: number;
  readonly marginLeftTwips: number;
  readonly headerTwips: number;
  readonly footerTwips: number;
  readonly gutterTwips: number;
  /** 分栏数；1 表示单栏。 */
  readonly columns: number;
  /** 栏间距。 */
  readonly columnSpaceTwips: number;
  /** 纸张名称提示（A4 / Letter 等），未知时为 undefined。 */
  readonly paperName?: string;
}

/** 默认 Letter 页面（Word 英文模板默认 8.5x11in，1in 页边距）。 */
export const DEFAULT_WORD_PAGE: OfficePageSetup = {
  widthTwips: 12240,
  heightTwips: 15840,
  marginTopTwips: 1440,
  marginRightTwips: 1440,
  marginBottomTwips: 1440,
  marginLeftTwips: 1440,
  headerTwips: 720,
  footerTwips: 720,
  gutterTwips: 0,
  columns: 1,
  columnSpaceTwips: 720,
  paperName: 'Letter',
};

/** twip -> CSS px（96 dpi）。 */
export function twipsToPx(value: number): number {
  return value / 15;
}

/** 取第一个匹配的正整数属性；兼容 `w:`/`ns0:` 等前缀。 */
function numberAttr(xml: string, name: string): number | undefined {
  const match = new RegExp(`(?:[A-Za-z_][\\w.-]*:)?${name}="(-?\\d+)"`).exec(xml);
  if (match === null) return undefined;
  const value = Number(match[1]);
  return Number.isFinite(value) ? value : undefined;
}

/** 从一段 `w:sectPr` XML 解析页面设置；缺省字段回落到 {@link DEFAULT_WORD_PAGE}。 */
export function parseWordPageSetup(sectPrXml: string, base: OfficePageSetup = DEFAULT_WORD_PAGE): OfficePageSetup {
  const pgSz = /<(?:\w+:)?pgSz\b[^>]*>/i.exec(sectPrXml)?.[0] ?? '';
  const pgMar = /<(?:\w+:)?pgMar\b[^>]*>/i.exec(sectPrXml)?.[0] ?? '';
  const cols = /<(?:\w+:)?cols\b[^>]*>/i.exec(sectPrXml)?.[0] ?? '';
  const width = numberAttr(pgSz, 'w') ?? base.widthTwips;
  const height = numberAttr(pgSz, 'h') ?? base.heightTwips;
  const columns = Math.max(1, Math.min(12, numberAttr(cols, 'num') ?? base.columns));
  const columnSpace = numberAttr(cols, 'space') ?? base.columnSpaceTwips;
  const setup: OfficePageSetup = {
    widthTwips: width,
    heightTwips: height,
    marginTopTwips: numberAttr(pgMar, 'top') ?? base.marginTopTwips,
    marginRightTwips: numberAttr(pgMar, 'right') ?? base.marginRightTwips,
    marginBottomTwips: numberAttr(pgMar, 'bottom') ?? base.marginBottomTwips,
    marginLeftTwips: numberAttr(pgMar, 'left') ?? base.marginLeftTwips,
    headerTwips: numberAttr(pgMar, 'header') ?? base.headerTwips,
    footerTwips: numberAttr(pgMar, 'footer') ?? base.footerTwips,
    gutterTwips: numberAttr(pgMar, 'gutter') ?? base.gutterTwips,
    columns,
    columnSpaceTwips: columnSpace,
  };
  return { ...setup, ...(paperNameOf(setup) === undefined ? {} : { paperName: paperNameOf(setup) }) };
}

/** 常见纸张识别（允许几 twip 的厂商误差）。 */
function paperNameOf(setup: Pick<OfficePageSetup, 'widthTwips' | 'heightTwips'>): string | undefined {
  const short = Math.min(setup.widthTwips, setup.heightTwips);
  const long = Math.max(setup.widthTwips, setup.heightTwips);
  if (Math.abs(short - 11906) <= 30 && Math.abs(long - 16838) <= 30) return 'A4';
  if (Math.abs(short - 12240) <= 30 && Math.abs(long - 15840) <= 30) return 'Letter';
  if (Math.abs(short - 11907) <= 40 && Math.abs(long - 16839) <= 40) return 'A4';
  if (Math.abs(short - 8419) <= 30 && Math.abs(long - 11906) <= 30) return 'A5';
  return undefined;
}

/** 内容区尺寸（CSS px）。 */
export function pageContentSize(setup: OfficePageSetup): {
  readonly widthPx: number;
  readonly heightPx: number;
  readonly columnWidthPx: number;
} {
  const widthTwips = Math.max(1, setup.widthTwips - setup.marginLeftTwips - setup.marginRightTwips - setup.gutterTwips);
  const heightTwips = Math.max(1, setup.heightTwips - setup.marginTopTwips - setup.marginBottomTwips);
  const columnWidth = Math.max(
    1,
    (widthTwips - Math.max(0, setup.columns - 1) * setup.columnSpaceTwips) / Math.max(1, setup.columns),
  );
  return {
    widthPx: twipsToPx(widthTwips),
    heightPx: twipsToPx(heightTwips),
    columnWidthPx: twipsToPx(columnWidth),
  };
}

/* ------------------------------------------------------------------ */
/* 样式表                                                              */
/* ------------------------------------------------------------------ */

/** 样式表解析结果：docDefaults + 段落样式（含 basedOn 链）。 */
export interface WordStyleSheet {
  readonly defaultRun: OfficeParagraphFormat;
  readonly defaultParagraph: OfficeParagraphFormat;
  readonly styles: ReadonlyMap<string, { readonly name: string; readonly basedOn?: string; readonly format: OfficeParagraphFormat }>;
}

const EMPTY_STYLES: WordStyleSheet = { defaultRun: {}, defaultParagraph: {}, styles: new Map() };

/** 合并多个格式片段；后者覆盖前者的已定义字段。 */
export function mergeWordFormat(...parts: readonly (OfficeParagraphFormat | undefined)[]): OfficeParagraphFormat {
  const result: Record<string, unknown> = {};
  for (const part of parts) {
    if (part === undefined) continue;
    for (const [key, value] of Object.entries(part)) if (value !== undefined) result[key] = value;
  }
  return result as OfficeParagraphFormat;
}

/** 解析 `w:rPr` 里的字符格式。 */
function parseWordRunProps(xml: string): OfficeParagraphFormat {
  const format: { -readonly [K in keyof OfficeParagraphFormat]: OfficeParagraphFormat[K] } = {};
  const flag = (name: string): boolean | undefined => {
    const tag = new RegExp(`<(?:(?:\\w+):)?${name}\\b([^>]*?)/?>`, 'i').exec(xml)?.[1];
    if (tag === undefined) return undefined;
    const value = /(?:[A-Za-z_][\w.-]*:)?val="([^"]+)"/i.exec(tag)?.[1]?.toLowerCase();
    return value === undefined || !['0', 'false', 'off', 'none'].includes(value);
  };
  const bold = flag('b');
  if (bold !== undefined) format.bold = bold;
  const italic = flag('i');
  if (italic !== undefined) format.italic = italic;
  const underline = flag('u');
  if (underline !== undefined) format.underline = underline;
  const halfPoints = numberAttr(/<(?:\w+:)?sz\b[^>]*>/i.exec(xml)?.[0] ?? '', 'val');
  if (halfPoints !== undefined && halfPoints > 0) format.fontSizePt = halfPoints / 2;
  const color = /<(?:\w+:)?color\b[^>]*?(?:[A-Za-z_][\w.-]*:)?val="([0-9A-Fa-f]{6})"/i.exec(xml)?.[1];
  if (color !== undefined) format.color = `#${color}`;
  const font = /<(?:\w+:)?rFonts\b[^>]*?(?:[A-Za-z_][\w.-]*:)?ascii="([^"]+)"/i.exec(xml)?.[1];
  if (font !== undefined && font.trim().length > 0 && !font.startsWith('+')) format.fontFamily = font.trim();
  return format;
}

/** 解析 `w:pPr` 里的段落格式（不含字符格式）。 */
function parseWordParagraphProps(xml: string): OfficeParagraphFormat {
  const format: { -readonly [K in keyof OfficeParagraphFormat]: OfficeParagraphFormat[K] } = {};
  const jc = /<(?:\w+:)?jc\b[^>]*?(?:[A-Za-z_][\w.-]*:)?val="([^"]+)"/i.exec(xml)?.[1]?.toLowerCase();
  if (jc !== undefined) {
    format.align = jc === 'center' ? 'center' : jc === 'right' || jc === 'end' ? 'right'
      : jc === 'both' || jc === 'justify' || jc === 'distribute' ? 'justify' : 'left';
  }
  const spacing = /<(?:\w+:)?spacing\b[^>]*>/i.exec(xml)?.[0] ?? '';
  const before = numberAttr(spacing, 'before');
  if (before !== undefined) format.spaceBeforeTwips = before;
  const after = numberAttr(spacing, 'after');
  if (after !== undefined) format.spaceAfterTwips = after;
  const line = numberAttr(spacing, 'line');
  const lineRule = /(?:[A-Za-z_][\w.-]*:)?lineRule="([^"]+)"/i.exec(spacing)?.[1]?.toLowerCase();
  if (line !== undefined && line > 0) {
    if (lineRule === 'auto' || lineRule === undefined) format.lineHeight = Math.max(0.8, Math.min(4, line / 240));
    else format.lineHeight = Math.max(0.8, Math.min(4, line / 240));
  }
  const ind = /<(?:\w+:)?ind\b[^>]*>/i.exec(xml)?.[0] ?? '';
  const left = numberAttr(ind, 'left') ?? numberAttr(ind, 'start');
  if (left !== undefined) format.indentLeftTwips = left;
  const firstLine = numberAttr(ind, 'firstLine');
  if (firstLine !== undefined) format.indentFirstLineTwips = firstLine;
  const hanging = numberAttr(ind, 'hanging');
  if (hanging !== undefined) format.indentFirstLineTwips = -hanging;
  if (/<(?:\w+:)?pageBreakBefore\b/i.test(xml)) format.pageBreakBefore = true;
  return format;
}

/**
 * 解析 `word/styles.xml`。
 * @param xml - styles.xml；缺失时返回空样式表。
 */
export function parseWordStyles(xml: string | undefined): WordStyleSheet {
  if (xml === undefined || xml.length === 0) return EMPTY_STYLES;
  const docDefaults = /<(?:\w+:)?docDefaults\b[\s\S]*?<\/(?:\w+:)?docDefaults>/i.exec(xml)?.[0] ?? '';
  const defaultRun = docDefaults.length === 0 ? {} : parseWordRunProps(
    /<(?:\w+:)?rPrDefault\b[\s\S]*?<\/(?:\w+:)?rPrDefault>/i.exec(docDefaults)?.[0] ?? '',
  );
  const defaultParagraph = docDefaults.length === 0 ? {} : parseWordParagraphProps(
    /<(?:\w+:)?pPrDefault\b[\s\S]*?<\/(?:\w+:)?pPrDefault>/i.exec(docDefaults)?.[0] ?? '',
  );
  const styles = new Map<string, { name: string; basedOn?: string; format: OfficeParagraphFormat }>();
  for (const match of xml.matchAll(/<(?:\w+:)?style\b([^>]*)>([\s\S]*?)<\/(?:\w+:)?style>/gi)) {
    const attrs = match[1];
    const type = /(?:[A-Za-z_][\w.-]*:)?type="([^"]+)"/i.exec(attrs)?.[1]?.toLowerCase();
    if (type !== undefined && type !== 'paragraph') continue;
    const id = /(?:[A-Za-z_][\w.-]*:)?styleId="([^"]+)"/i.exec(attrs)?.[1];
    if (id === undefined) continue;
    const body = match[2];
    const name = /<(?:\w+:)?name\b[^>]*?(?:[A-Za-z_][\w.-]*:)?val="([^"]+)"/i.exec(body)?.[1] ?? id;
    const basedOn = /<(?:\w+:)?basedOn\b[^>]*?(?:[A-Za-z_][\w.-]*:)?val="([^"]+)"/i.exec(body)?.[1];
    const pPrXml = /<(?:\w+:)?pPr\b[^>]*>([\s\S]*?)<\/(?:\w+:)?pPr>/i.exec(body)?.[1] ?? '';
    const rPrXml = /<(?:\w+:)?rPr\b[^>]*>([\s\S]*?)<\/(?:\w+:)?rPr>/i.exec(body)?.[1] ?? '';
    const heading = /heading\s*([1-9])/i.exec(name)?.[1] ?? /^heading\s*([1-9])$/i.exec(id)?.[1];
    const format = mergeWordFormat(
      parseWordParagraphProps(pPrXml),
      parseWordRunProps(rPrXml),
      heading === undefined ? undefined : { heading: Number(heading) },
    );
    styles.set(id, { name, ...(basedOn === undefined ? {} : { basedOn }), format });
  }
  return { defaultRun, defaultParagraph, styles };
}

/** 截取一段 XML 中第一个完整标签的内容。 */
function innerOf(xml: string, tag: string): string {
  const match = new RegExp(`<(?:(?:\\w+):)?${tag}\\b[^>]*>([\\s\\S]*?)<\\/(?:(?:\\w+):)?${tag}>`, 'i').exec(xml);
  return match?.[1] ?? '';
}

/**
 * 解析一个 `w:p` 的完整段落格式：样式继承 + 直接 pPr + 段落标记/首个 run 的字符格式。
 * @param paragraphXml - 一个 `<w:p>` 的 XML。
 * @param sheet - 样式表。
 */
export function parseWordParagraphFormat(paragraphXml: string, sheet: WordStyleSheet): OfficeParagraphFormat | undefined {
  const pPr = innerOf(paragraphXml, 'pPr');
  const styleId = /<(?:\w+:)?pStyle\b[^>]*?(?:[A-Za-z_][\w.-]*:)?val="([^"]+)"/i.exec(pPr)?.[1];
  const style = resolveWordStyle(sheet, styleId);
  const direct = parseWordParagraphProps(pPr);
  const paraMarkRun = pPr.length === 0 ? '' : innerOf(pPr, 'rPr');
  const firstRunBody = /<(?:\w+:)?r\b(?=[\s/>])[^>]*>([\s\S]*?)<\/(?:\w+:)?r>/i.exec(paragraphXml)?.[1] ?? '';
  const runFormat = firstRunBody.length === 0 ? {} : parseWordRunProps(innerOf(firstRunBody, 'rPr'));
  const outline = /<(?:\w+:)?outlineLvl\b[^>]*?(?:[A-Za-z_][\w.-]*:)?val="(\d+)"/i.exec(pPr)?.[1];
  const format = mergeWordFormat(
    style,
    direct,
    parseWordRunProps(paraMarkRun),
    runFormat,
    outline === undefined ? undefined : { heading: Math.min(9, Number(outline) + 1), outlineLevel: Number(outline) },
  );
  return Object.keys(format).length === 0 ? undefined : format;
}

/** 沿 basedOn 链解析段落样式。 */
export function resolveWordStyle(sheet: WordStyleSheet, styleId: string | undefined): OfficeParagraphFormat {
  if (styleId === undefined || styleId.length === 0) return {};
  const chain: OfficeParagraphFormat[] = [];
  const visited = new Set<string>();
  let current: string | undefined = styleId;
  while (current !== undefined && !visited.has(current) && visited.size < 8) {
    visited.add(current);
    const style = sheet.styles.get(current);
    if (style === undefined) break;
    chain.unshift(style.format);
    current = style.basedOn;
  }
  return mergeWordFormat(sheet.defaultParagraph, sheet.defaultRun, ...chain);
}

/* ------------------------------------------------------------------ */
/* 分页                                                                */
/* ------------------------------------------------------------------ */

/** 一页里的栏内容。 */
export interface WordPage {
  readonly number: number;
  readonly section: number;
  readonly setup: OfficePageSetup;
  /** 每栏的块列表；空栏也保留，保证双栏版式稳定。 */
  readonly columns: readonly (readonly OfficeBlock[])[];
}

/** 估算一行文本能放多少字符（CJK 字符宽度更大，按 1.8 个西文字符计）。 */
function estimateCharsPerLine(text: string, columnWidthPx: number, fontSizePt: number): number {
  const averageCharPx = fontSizePt * (96 / 72) * 0.55;
  const latin = Math.max(6, Math.floor(columnWidthPx / Math.max(1, averageCharPx)));
  let units = 0;
  for (const char of text) units += /[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]/.test(char) ? 1.8 : 1;
  const cjkEquivalent = Math.max(1, units);
  return Math.max(1, Math.floor(latin * (text.length / cjkEquivalent)));
}

/** 估算段落/表格块在给定栏宽下的高度（px）。 */
export function estimateWordBlockHeight(block: OfficeBlock, columnWidthPx: number): number {
  if (block.kind === 'table') {
    let height = 6;
    for (const row of block.rows) {
      let maxLines = 1;
      const cellWidth = Math.max(24, columnWidthPx / Math.max(1, row.length) - 10);
      for (const cell of row) {
        const lines = cell.split('\n').reduce(
          (sum, part) => sum + Math.max(1, Math.ceil(part.length / estimateCharsPerLine(part, cellWidth, 10.5))), 0,
        );
        maxLines = Math.max(maxLines, lines);
      }
      height += maxLines * 10.5 * (96 / 72) * 1.35 + 6;
    }
    return height + 10;
  }
  const format = block.format;
  const heading = block.heading;
  const fontSizePt = format?.fontSizePt ?? (heading === 1 ? 20 : heading === 2 ? 16 : heading === 3 ? 14 : 11);
  const lineHeight = format?.lineHeight ?? 1.25;
  const linePx = fontSizePt * (96 / 72) * lineHeight;
  const lines = block.text.split('\n').reduce((sum, part) => sum + Math.max(1, Math.ceil(estimateCharsPerLine(part, Math.max(24, columnWidthPx - (format?.indentLeftTwips ?? 0) / 15), fontSizePt))), 0);
  return lines * linePx + (format?.spaceBeforeTwips ?? 0) / 15 + (format?.spaceAfterTwips ?? 0) / 15 + 4;
}

/**
 * 估算分页与分栏。
 *
 * @param document - 解析后的 Word 文档（带 `sections`）。
 * @returns 从 1 开始连续编号的页面。
 */
export function paginateWordDocument(document: OfficeTextDocument): readonly WordPage[] {
  const sections = document.sections !== undefined && document.sections.length > 0
    ? document.sections
    : [{ setup: DEFAULT_WORD_PAGE, startBlock: 0, endBlock: document.blocks.length - 1 }];
  const pages: WordPage[] = [];
  let pageNumber = 1;
  for (const [sectionIndex, section] of sections.entries()) {
    const setup = section.setup;
    const { heightPx, columnWidthPx } = pageContentSize(setup);
    const blocks = document.blocks.slice(section.startBlock, section.endBlock + 1);
    let pageColumns: OfficeBlock[][] = Array.from({ length: setup.columns }, () => []);
    let columnHeights = new Array<number>(setup.columns).fill(0);
    let currentColumn = 0;
    let pageHasContent = false;
    const flushPage = (): void => {
      pages.push({ number: pageNumber, section: sectionIndex, setup, columns: pageColumns.map((column) => [...column]) });
      pageNumber += 1;
      pageColumns = Array.from({ length: setup.columns }, () => []);
      columnHeights = new Array<number>(setup.columns).fill(0);
      currentColumn = 0;
      pageHasContent = false;
    };
    for (const [index, block] of blocks.entries()) {
      const height = estimateWordBlockHeight(block, columnWidthPx);
      const explicitBreak = block.kind === 'paragraph' && block.format?.pageBreakBefore === true;
      if (explicitBreak && pageHasContent) flushPage();
      if (pageHasContent && columnHeights[currentColumn] + height > heightPx) {
        if (currentColumn < setup.columns - 1) {
          currentColumn += 1;
        } else {
          flushPage();
        }
      }
      pageColumns[currentColumn].push(block);
      columnHeights[currentColumn] += height;
      pageHasContent = true;
      // 标记下一页强制分页（如 `w:br type="page"` 由解析器放在下一段上）。
      const next = blocks[index + 1];
      if (block.kind === 'paragraph' && block.breakPageAfter === true && next !== undefined) {
        // 只有还有后续块时才分页，避免最后多出一张空白页。
        if (index + 1 < blocks.length) flushPage();
      }
    }
    // 一个 section 即使为空也保留一页（Word 会显示空白页）。
    if (pageHasContent || pageColumns.every((column) => column.length === 0)) flushPage();
  }
  return pages;
}
