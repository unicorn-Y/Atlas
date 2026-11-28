import { t } from '../../../../services/i18n';
/**
 * Office 文档的只读文本提取：docx / pptx / odt / odp。
 *
 * 不渲染版式、不执行宏、不访问外部资源：只解 ZIP、读主 XML、按段落/表格/
 * 幻灯片抽出文本，足以核对内容与引用。旧二进制格式（doc/ppt/pages/numbers）
 * 明确抛 `legacy`，由 Body 降级到隔离渲染或用外部程序打开。
 */
import { OfficePreviewError } from './error';
import { isLegacyOffice, OFFICE_PARSEABLE_FORMATS, type OfficeFormat } from './format';
import { ZipReadError, readZip, zipNames, zipText } from './zip';

export { isLegacyOffice, OFFICE_LEGACY_FORMATS, OFFICE_PARSEABLE_FORMATS, officeFormat } from './format';
export type { OfficeFormat } from './format';

/** 文本块。 */
export interface OfficeParagraphBlock {
  readonly kind: 'paragraph';
  readonly text: string;
  /** 标题层级（1 起）；正文为 undefined。 */
  readonly heading?: number;
}

/** 表格块。 */
export interface OfficeTableBlock {
  readonly kind: 'table';
  readonly rows: readonly (readonly string[])[];
}

export type OfficeBlock = OfficeParagraphBlock | OfficeTableBlock;

/** Word / ODT 文本预览。 */
export interface OfficeTextDocument {
  readonly kind: 'document';
  readonly blocks: readonly OfficeBlock[];
  readonly fonts: readonly string[];
  readonly truncated: boolean;
  readonly charCount: number;
}

/** 幻灯片中的一行文字。 */
export interface OfficeTextLine {
  readonly text: string;
  /** 缩进层级（0 起）。 */
  readonly level: number;
}

/** A selectable PPTX shape with a stable location and text fingerprint. */
export interface OfficeSlideElement {
  readonly id: string;
  readonly kind: 'shape' | 'table' | 'graphic';
  readonly text: string;
  readonly fingerprint: string;
}

/** 一页幻灯片。 */
export interface OfficeSlide {
  readonly number: number;
  readonly title: string;
  readonly lines: readonly OfficeTextLine[];
  readonly elements: readonly OfficeSlideElement[];
  readonly fingerprint: string;
}

function textFingerprint(text: string): string {
  // Stable compact drift marker. It is an identity hint, not a cryptographic digest.
  let hash = 0x811c9dc5;
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return `fnv1a32:${(hash >>> 0).toString(16).padStart(8, '0')}`;
}

/** PPTX / ODP 演示文稿预览。 */
export interface OfficePresentation {
  readonly kind: 'presentation';
  readonly slides: readonly OfficeSlide[];
  readonly fonts: readonly string[];
  readonly truncated: boolean;
  readonly charCount: number;
}

export type OfficePreview = OfficeTextDocument | OfficePresentation;

/** 解析上限。 */
export interface OfficeLimits {
  readonly maxBytes: number;
  /** 全文最多保留多少字符。 */
  readonly maxTextChars: number;
  /** 段落/表格/幻灯片块数上限。 */
  readonly maxBlocks: number;
}

/** 默认上限：64 MB / 150 万字符 / 5000 块。 */
export const DEFAULT_OFFICE_LIMITS: OfficeLimits = {
  maxBytes: 64 * 1024 * 1024,
  maxTextChars: 1_500_000,
  maxBlocks: 5_000,
};

/** 共享字符/块预算；超限时截断并置 truncated。 */
interface Budget {
  chars: number;
  blocks: number;
  readonly maxChars: number;
  readonly maxBlocks: number;
  truncated: boolean;
  fonts: Set<string>;
}

function budgetOf(limits: OfficeLimits): Budget {
  return { chars: 0, blocks: 0, maxChars: limits.maxTextChars, maxBlocks: limits.maxBlocks, truncated: false, fonts: new Set() };
}

/** 按预算截取文本；返回空串表示预算已耗尽。 */
function take(budget: Budget, text: string): string {
  if (text.length === 0) return '';
  const remaining = budget.maxChars - budget.chars;
  if (remaining <= 0) { budget.truncated = true; return ''; }
  if (text.length > remaining) { budget.truncated = true; budget.chars = budget.maxChars; return text.slice(0, remaining); }
  budget.chars += text.length;
  return text;
}

function blocksLeft(budget: Budget): boolean {
  if (budget.blocks >= budget.maxBlocks) { budget.truncated = true; return false; }
  budget.blocks += 1;
  return true;
}

/** 解码 XML 实体与数字字符引用。 */
export function decodeXmlEntities(text: string): string {
  return text.replace(/&(#x?[0-9a-fA-F]+|[a-zA-Z]+);/g, (match, entity: string) => {
    if (entity.startsWith('#x') || entity.startsWith('#X')) {
      const code = Number.parseInt(entity.slice(2), 16);
      return Number.isFinite(code) ? String.fromCodePoint(code) : match;
    }
    if (entity.startsWith('#')) {
      const code = Number.parseInt(entity.slice(1), 10);
      return Number.isFinite(code) ? String.fromCodePoint(code) : match;
    }
    switch (entity) {
      case 'amp': return '&';
      case 'lt': return '<';
      case 'gt': return '>';
      case 'quot': return '"';
      case 'apos': return "'";
      case 'nbsp': return '\u00a0';
      default: return match;
    }
  });
}

function addFont(budget: Budget, family: string | undefined): void {
  if (family === undefined) return;
  const name = family.trim();
  // 主题字体（+mn-lt / +mj-ea）不是具体字体名，不参与缺失提示。
  if (name.length === 0 || name.startsWith('+')) return;
  budget.fonts.add(name);
}

/** 抽取 Word 段落中的可见文本（含制表符与换行）。 */
function wordParagraphText(xml: string): string {
  let text = '';
  const pattern = /<(?:\w+:)?(t|tab|br|cr)(?=[\s/>])[^>]*?(?:\/>|>([\s\S]*?)<\/(?:\w+:)?\1>)/g;
  for (const match of xml.matchAll(pattern)) {
    if (match[1] === 'tab') text += '\t';
    else if (match[1] === 'br' || match[1] === 'cr') text += '\n';
    else text += decodeXmlEntities(match[2] ?? '');
  }
  return text;
}

function wordHeadingLevel(xml: string): number | undefined {
  const style = /<(?:\w+:)?pStyle\b[^>]*w:val="([^"]+)"/.exec(xml)?.[1] ?? '';
  const outline = /<(?:\w+:)?outlineLvl\b[^>]*w:val="(\d+)"/.exec(xml)?.[1];
  if (outline !== undefined) return Math.min(9, Number(outline) + 1);
  const heading = /heading\s*([1-9])/i.exec(style);
  return heading === null ? undefined : Number(heading[1]);
}

/**
 * 解析 `word/document.xml`。
 * @param xml - 主文档 XML。
 * @param limits - 解析上限。
 * @returns 段落/表格块与字体。
 */
export function parseDocxXml(xml: string, limits: OfficeLimits = DEFAULT_OFFICE_LIMITS): OfficeTextDocument {
  const budget = budgetOf(limits);
  const blocks: OfficeBlock[] = [];
  for (const match of xml.matchAll(/<(\w+):(p|tbl)(?=[\s/>])[^>]*>[\s\S]*?<\/\1:\2>/g)) {
    if (match[1] !== 'w') continue;
    if (match[2] === 'tbl') {
      if (!blocksLeft(budget)) break;
      const table = wordTable(match[0], budget);
      if (table.rows.length > 0) blocks.push(table);
      continue;
    }
    const text = wordParagraphText(match[0]).trim();
    if (text.length === 0) continue;
    if (!blocksLeft(budget)) break;
    const taken = take(budget, text);
    if (taken.length === 0) break;
    const heading = wordHeadingLevel(match[0]);
    blocks.push(heading === undefined ? { kind: 'paragraph', text: taken } : { kind: 'paragraph', text: taken, heading });
  }
  for (const match of xml.matchAll(/<(?:\w+:)?rFonts\b[^>]*?w:ascii="([^"]+)"/g)) addFont(budget, match[1]);
  for (const match of xml.matchAll(/<(?:\w+:)?rFonts\b[^>]*?w:hAnsi="([^"]+)"/g)) addFont(budget, match[1]);
  return { kind: 'document', blocks, fonts: [...budget.fonts].sort(), truncated: budget.truncated, charCount: budget.chars };
}

function wordTable(xml: string, budget: Budget): OfficeTableBlock {
  const rows: string[][] = [];
  for (const rowMatch of xml.matchAll(/<(?:\w+:)?tr(?=[\s/>])[^>]*>[\s\S]*?<\/(?:\w+:)?tr>/g)) {
    const cells: string[] = [];
    for (const cellMatch of rowMatch[0].matchAll(/<(?:\w+:)?tc(?=[\s/>])[^>]*>[\s\S]*?<\/(?:\w+:)?tc>/g)) {
      const paragraphs = [...cellMatch[0].matchAll(/<\w+:p(?=[\s/>])[^>]*>[\s\S]*?<\/\w+:p>/g)]
        .map((paragraph) => take(budget, wordParagraphText(paragraph[0]).trim()))
        .filter((text) => text.length > 0);
      cells.push(paragraphs.join('\n'));
    }
    if (cells.length > 0) rows.push(cells);
  }
  return { kind: 'table', rows };
}

/**
 * 解析一页幻灯片 XML。
 * @param xml - `ppt/slides/slideN.xml` 内容。
 * @param number - 1 起的页号。
 * @param budget - 共享预算（可选）。
 * @returns 幻灯片文本。
 */
export function parsePptxSlideXml(xml: string, number: number, budget: Budget = budgetOf(DEFAULT_OFFICE_LIMITS)): OfficeSlide {
  const lines: OfficeTextLine[] = [];
  const elements: OfficeSlideElement[] = [];
  let placeholderTitle = '';
  for (const paragraph of xml.matchAll(/<\w+:p(?=[\s/>])[^>]*>[\s\S]*?<\/\w+:p>/g)) {
    const body = paragraph[0];
    const level = Number(/<(?:\w+:)?pPr\b[^>]*?\blvl="(\d+)"/.exec(body)?.[1] ?? 0);
    let text = '';
    for (const run of body.matchAll(/<(\w+):(t|br|tab)(?=[\s/>])[^>]*?(?:\/>|>([\s\S]*?)<\/\1:\2>)/g)) {
      if (run[2] === 'br') text += '\n';
      else if (run[2] === 'tab') text += '\t';
      else text += decodeXmlEntities(run[3] ?? '');
    }
    const cleaned = text.trim();
    if (cleaned.length === 0) continue;
    const taken = take(budget, cleaned);
    if (taken.length === 0) break;
    linePush(lines, { text: taken, level: Number.isFinite(level) ? level : 0 });
    if (placeholderTitle.length === 0 && /<(?:\w+:)?ph\b[^>]*type="(?:title|ctrTitle)"/.test(body)) placeholderTitle = taken;
  }
  for (const match of xml.matchAll(/<(?:\w+:)?(?:latin|ea|cs)\b[^>]*?typeface="([^"]+)"/g)) addFont(budget, match[1]);
  const title = placeholderTitle.length > 0 ? placeholderTitle : lines[0]?.text ?? `幻灯片 ${number}`;
  let fallbackIndex = 0;
  for (const match of xml.matchAll(/<(\w+):(sp|graphicFrame|pic|cxnSp)(?=[\s/>])[^>]*>[\s\S]*?<\/\1:\2>/g)) {
    const body = match[0];
    const text = [...body.matchAll(/<(\w+):t(?=[\s/>])[^>]*>([\s\S]*?)<\/\1:t>/g)]
      .map((part) => decodeXmlEntities(part[2] ?? '').trim()).filter(Boolean).join(' ');
    if (!text) continue;
    const id = /<(?:\w+:)?cNvPr\b[^>]*\bid="(\d+)"/.exec(body)?.[1] ?? String(++fallbackIndex);
    const tag = match[2];
    const kind: OfficeSlideElement['kind'] = tag === 'graphicFrame' ? 'table' : tag === 'pic' ? 'graphic' : 'shape';
    elements.push({ id, kind, text: text.slice(0, 8_000), fingerprint: textFingerprint(text) });
  }
  const joined = lines.map((line) => line.text).join('\n');
  return { number, title, lines, elements: elements.slice(0, 500), fingerprint: textFingerprint(joined) };
}

function linePush(lines: OfficeTextLine[], line: OfficeTextLine): void {
  if (lines.length < 500) lines.push(line);
}

/** 把 ODF 内联 XML 还原成文本。 */
function odfInlineText(xml: string): string {
  const text = xml
    .replace(/<text:s\b[^>]*\/>/g, ' ')
    .replace(/<text:tab\b[^>]*\/>/g, '\t')
    .replace(/<text:line-break\b[^>]*\/>/g, '\n')
    .replace(/<[^>]+>/g, '');
  return decodeXmlEntities(text);
}

/**
 * 解析 ODT 的 `content.xml`。
 * @param xml - content.xml。
 * @param limits - 解析上限。
 * @returns 段落/表格块与字体。
 */
export function parseOdtXml(xml: string, limits: OfficeLimits = DEFAULT_OFFICE_LIMITS): OfficeTextDocument {
  const budget = budgetOf(limits);
  const blocks: OfficeBlock[] = [];
  const tablePattern = /<table:table\b[^>]*>[\s\S]*?<\/table:table>/g;
  // 表格单元格里也有 text:p；先从段落流里剔除整张表，避免正文与表格重复。
  const withoutTables = xml.replace(tablePattern, '');
  for (const match of withoutTables.matchAll(/<text:(h|p)\b[^>]*>[\s\S]*?<\/text:\1>/g)) {
    const text = odfInlineText(match[0]).trim();
    if (text.length === 0) continue;
    if (!blocksLeft(budget)) break;
    const taken = take(budget, text);
    if (taken.length === 0) break;
    if (match[1] === 'h') {
      const level = Number(/outline-level="(\d+)"/.exec(match[0])?.[1] ?? 1);
      blocks.push({ kind: 'paragraph', text: taken, heading: Math.max(1, Math.min(9, level)) });
    } else blocks.push({ kind: 'paragraph', text: taken });
  }
  for (const tableMatch of xml.matchAll(tablePattern)) {
    if (!blocksLeft(budget)) break;
    const rows: string[][] = [];
    for (const rowMatch of tableMatch[0].matchAll(/<table:table-row\b[^>]*>[\s\S]*?<\/table:table-row>/g)) {
      const cells: string[] = [];
      for (const cellMatch of rowMatch[0].matchAll(/<table:table-cell\b[^>]*>[\s\S]*?<\/table:table-cell>/g)) {
        const paragraphs = [...cellMatch[0].matchAll(/<text:p\b[^>]*>[\s\S]*?<\/text:p>/g)]
          .map((paragraph) => take(budget, odfInlineText(paragraph[0]).trim()))
          .filter((text) => text.length > 0);
        cells.push(paragraphs.join('\n'));
      }
      if (cells.length > 0) rows.push(cells);
    }
    if (rows.length > 0) blocks.push({ kind: 'table', rows });
  }
  for (const match of xml.matchAll(/style:font-name="([^"]+)"/g)) addFont(budget, match[1]);
  for (const match of xml.matchAll(/svg:font-family="([^"]+)"/g)) addFont(budget, match[1].replace(/^['"]|['"]$/g, ''));
  return { kind: 'document', blocks, fonts: [...budget.fonts].sort(), truncated: budget.truncated, charCount: budget.chars };
}

/**
 * 解析 ODP 的 `content.xml`。
 * @param xml - content.xml。
 * @param limits - 解析上限。
 * @returns 演示文稿。
 */
export function parseOdpXml(xml: string, limits: OfficeLimits = DEFAULT_OFFICE_LIMITS): OfficePresentation {
  const budget = budgetOf(limits);
  const slides: OfficeSlide[] = [];
  for (const page of xml.matchAll(/<draw:page\b[^>]*>[\s\S]*?<\/draw:page>/g)) {
    if (!blocksLeft(budget)) break;
    const lines: OfficeTextLine[] = [];
    for (const paragraph of page[0].matchAll(/<text:p\b[^>]*>[\s\S]*?<\/text:p>/g)) {
      const text = odfInlineText(paragraph[0]).trim();
      if (text.length === 0) continue;
      const taken = take(budget, text);
      if (taken.length === 0) break;
      lines.push({ text: taken, level: 0 });
    }
    if (lines.length === 0) continue;
    slides.push({ number: slides.length + 1, title: lines[0].text, lines, elements: [], fingerprint: textFingerprint(lines.map((line) => line.text).join('\n')) });
  }
  for (const match of xml.matchAll(/svg:font-family="([^"]+)"/g)) addFont(budget, match[1].replace(/^['"]|['"]$/g, ''));
  return { kind: 'presentation', slides, fonts: [...budget.fonts].sort(), truncated: budget.truncated, charCount: budget.chars };
}

function fromZipError(error: unknown): unknown {
  if (error instanceof ZipReadError) {
    return new OfficePreviewError(error.code === 'tooLarge' ? 'tooLarge' : 'invalid', error.message, { cause: error });
  }
  return error;
}

/**
 * 解析 Office 文档字节。
 * @param bytes - 完整文件字节。
 * @param format - 后缀决定的格式。
 * @param limits - 解析上限。
 * @param options - 中止信号。
 * @returns 文本模型；旧格式抛 `legacy`。
 */
export async function parseOffice(
  bytes: Uint8Array,
  format: OfficeFormat,
  limits: OfficeLimits = DEFAULT_OFFICE_LIMITS,
  options: { readonly signal?: AbortSignal } = {},
): Promise<OfficePreview> {
  options.signal?.throwIfAborted();
  if (bytes.byteLength > limits.maxBytes) throw new OfficePreviewError('tooLarge', t("文件超过预览大小上限"));
  if (isLegacyOffice(format)) throw new OfficePreviewError('legacy', t("旧二进制 Office 格式需要外部程序或隔离渲染"));
  if (!(OFFICE_PARSEABLE_FORMATS as readonly string[]).includes(format)) {
    throw new OfficePreviewError('unsupported', t(`不支持的 Office 格式：${format}`));
  }
  let entries: Map<string, Uint8Array>;
  try { entries = await readZip(bytes); }
  catch (error) { throw fromZipError(error); }
  options.signal?.throwIfAborted();
  try {
    if (format === 'docx') return parseDocxXml(zipText(entries, 'word/document.xml'), limits);
    if (format === 'odt') return parseOdtXml(zipText(entries, 'content.xml'), limits);
    if (format === 'odp') return parseOdpXml(zipText(entries, 'content.xml'), limits);
    const names = zipNames(entries, /^ppt\/slides\/slide\d+\.xml$/i)
      .sort((left, right) => Number(/(\d+)\.xml$/i.exec(left)?.[1] ?? 0) - Number(/(\d+)\.xml$/i.exec(right)?.[1] ?? 0));
    // 空模板（例如 python-pptx 的 default.pptx）没有幻灯片，是合法的空文稿。
    if (names.length === 0) {
      return { kind: 'presentation', slides: [], fonts: [], truncated: false, charCount: 0 };
    }
    const budget = budgetOf(limits);
    const slides: OfficeSlide[] = [];
    for (const [index, name] of names.entries()) {
      options.signal?.throwIfAborted();
      if (slides.length >= limits.maxBlocks) { budget.truncated = true; break; }
      const slide = parsePptxSlideXml(zipText(entries, name), index + 1, budget);
      if (slide.lines.length > 0) slides.push(slide);
    }
    return { kind: 'presentation', slides, fonts: [...budget.fonts].sort(), truncated: budget.truncated, charCount: budget.chars };
  } catch (error) {
    if (error instanceof OfficePreviewError) throw error;
    throw new OfficePreviewError('invalid', error instanceof Error ? error.message : String(error), { cause: error });
  }
}
