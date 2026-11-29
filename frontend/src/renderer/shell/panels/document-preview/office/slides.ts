/**
 * PowerPoint 真实版面模型：幻灯片尺寸、形状坐标、表格网格与命中测试。
 *
 * 解析保持与文本抽取同级的轻量策略（ZIP + 正则 XML），不引入渲染引擎：
 * - 从 `ppt/presentation.xml` 读 `p:sldSz`（EMU）；
 * - 从 `p:sp` / `p:pic` / `p:graphicFrame` / `p:cxnSp` 读 `a:xfrm` 坐标；
 * - 占位符没有坐标时从 slideLayout 的同 idx/type 占位符继承；
 * - `a:tbl` 读 `a:tblGrid` 列宽、`a:tr@h` 行高、`a:tc` 的 gridSpan/rowSpan；
 * - 图片通过 slide rels 的 `r:embed` 解析成 data URL；单图与总量有上限。
 *
 * 限制：SmartArt/图表不栅格化（保留占位框与文字），组合形状按仿射映射展开，
 * 主题色只映射常用 Office 主题槽位，字体度量以浏览器为准。
 */
import { pptxShapeAnchor } from '../document/anchors';

/** EMU -> CSS px（96 dpi：914400 EMU = 1 inch = 96 px）。 */
export const EMU_PER_PX = 9525;

/** 形状外框，单位 EMU。 */
export interface OfficeSlideBox {
  readonly x: number;
  readonly y: number;
  readonly width: number;
  readonly height: number;
  /** 顺时针旋转角度（度），未知为 0。 */
  readonly rotation?: number;
}

/** 文本运行样式。 */
export interface OfficeSlideTextStyle {
  readonly bold?: boolean;
  readonly italic?: boolean;
  readonly underline?: boolean;
  readonly fontSizePt?: number;
  readonly color?: string;
  readonly fontFamily?: string;
}

/** 一段幻灯片文字。 */
export interface OfficeSlideParagraph {
  readonly text: string;
  /** 0 起的缩进层级。 */
  readonly level: number;
  readonly align?: 'left' | 'center' | 'right' | 'justify';
  readonly style?: OfficeSlideTextStyle;
  readonly bullet?: boolean;
}

/** 表格单元格。行列均为 1 起，并记录合并跨度。 */
export interface OfficeSlideTableCell {
  readonly row: number;
  readonly column: number;
  readonly rowSpan: number;
  readonly columnSpan: number;
  readonly text: string;
  readonly style?: OfficeSlideTextStyle;
}

/** 表格的一行。 */
export interface OfficeSlideTableRow {
  readonly heightEmu: number;
  readonly cells: readonly OfficeSlideTableCell[];
}

/** 幻灯片里的表格。 */
export interface OfficeSlideTable {
  readonly columnWidthsEmu: readonly number[];
  readonly rows: readonly OfficeSlideTableRow[];
  readonly columns: number;
}

/** 幻灯片上的一个真实版面元素。 */
export interface OfficeSlideShape {
  readonly id: string;
  readonly name?: string;
  readonly kind: 'shape' | 'table' | 'image' | 'graphic' | 'connector';
  readonly box?: OfficeSlideBox;
  readonly paragraphs: readonly OfficeSlideParagraph[];
  readonly table?: OfficeSlideTable;
  readonly image?: { readonly dataUrl: string; readonly alt?: string };
  readonly fill?: string;
  readonly rotation?: number;
  /** 元素文字指纹，用于引用漂移检测。 */
  readonly fingerprint: string;
}

/** 一页幻灯片的版面。 */
export interface OfficeSlideLayout {
  readonly slideNumber: number;
  readonly widthEmu: number;
  readonly heightEmu: number;
  readonly background?: string;
  readonly shapes: readonly OfficeSlideShape[];
}

/** 命中结果：形状 + 可选表格单元格。 */
export interface OfficeSlideHit {
  readonly shape: OfficeSlideShape;
  readonly cell?: OfficeSlideTableCell;
  readonly anchor: string;
  readonly text: string;
  readonly fingerprint: string;
}

/** slideLayout 上的占位符坐标，供没有 xfrm 的占位符继承。 */
export interface PptxPlaceholderBox {
  readonly type?: string;
  readonly idx?: string;
  readonly box?: OfficeSlideBox;
}

/** 解析选项。 */
export interface PptxSlideLayoutOptions {
  readonly slideNumber?: number;
  readonly widthEmu?: number;
  readonly heightEmu?: number;
  readonly layoutPlaceholders?: ReadonlyMap<string, PptxPlaceholderBox>;
  /** rId -> data URL（来自 slide rels 与 ppt/media）。 */
  readonly mediaByRelId?: ReadonlyMap<string, string>;
}

/** OOXML 关系。 */
export interface PptxRelationship {
  readonly id: string;
  readonly type: string;
  readonly target: string;
}

/** 默认 16:9 宽屏（13.333 x 7.5 inch）。 */
export const DEFAULT_SLIDE_SIZE = { widthEmu: 12192000, heightEmu: 6858000 } as const;

function numberAttr(xml: string, name: string): number | undefined {
  const match = new RegExp(`(?:[A-Za-z_][\\w.-]*:)?${name}="(-?\\d+(?:\\.\\d+)?)"`).exec(xml);
  if (match === null) return undefined;
  const value = Number(match[1]);
  return Number.isFinite(value) ? value : undefined;
}

function decodeXml(text: string): string {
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

function textFingerprint(text: string): string {
  let hash = 0x811c9dc5;
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return `fnv1a32:${(hash >>> 0).toString(16).padStart(8, '0')}`;
}

/** 常用主题色槽位。 */
const THEME_COLORS: Record<string, string> = {
  tx1: '#000000', tx2: '#44546a', bg1: '#ffffff', bg2: '#e7e6e6',
  accent1: '#4472c4', accent2: '#ed7d31', accent3: '#a5a5a5', accent4: '#ffc000',
  accent5: '#5b9bd5', accent6: '#70ad47', hlink: '#0563c1',
};

/** 把 solidFill 里的 srgbClr/schemeClr 解成十六进制颜色。 */
function parseColor(fillXml: string | undefined): string | undefined {
  if (fillXml === undefined) return undefined;
  const rgb = /<(?:\w+:)?srgbClr\b[^>]*?(?:[A-Za-z_][\w.-]*:)?val="([0-9A-Fa-f]{6})"/i.exec(fillXml)?.[1];
  if (rgb !== undefined) return `#${rgb}`;
  const scheme = /<(?:\w+:)?schemeClr\b[^>]*?(?:[A-Za-z_][\w.-]*:)?val="([^"]+)"/i.exec(fillXml)?.[1];
  return scheme === undefined ? undefined : THEME_COLORS[scheme];
}

/** 从 XML 取第一个 `a:xfrm` 的外框。 */
export function parsePptxBox(xml: string): OfficeSlideBox | undefined {
  const xfrm = /<(?:\w+:)?xfrm\b[^>]*>([\s\S]*?)<\/(?:\w+:)?xfrm>/i.exec(xml)?.[1];
  if (xfrm === undefined) return undefined;
  const off = /<(?:\w+:)?off\b[^>]*>/i.exec(xfrm)?.[0] ?? '';
  const ext = /<(?:\w+:)?ext\b[^>]*>/i.exec(xfrm)?.[0] ?? '';
  const x = numberAttr(off, 'x');
  const y = numberAttr(off, 'y');
  const width = numberAttr(ext, 'cx');
  const height = numberAttr(ext, 'cy');
  if (x === undefined || y === undefined || width === undefined || height === undefined) return undefined;
  if (width <= 0 || height <= 0) return undefined;
  const rotation = numberAttr(/<(?:\w+:)?xfrm\b[^>]*>/i.exec(xml)?.[0] ?? '', 'rot');
  return { x, y, width, height, ...(rotation === undefined ? {} : { rotation: rotation / 60_000 }) };
}

/** 解析 `ppt/presentation.xml` 的幻灯片尺寸。 */
export function parsePptxPresentationSize(xml: string | undefined): { widthEmu: number; heightEmu: number } {
  if (xml === undefined) return { ...DEFAULT_SLIDE_SIZE };
  const tag = /<(?:\w+:)?sldSz\b[^>]*>/i.exec(xml)?.[0] ?? '';
  const width = numberAttr(tag, 'cx');
  const height = numberAttr(tag, 'cy');
  if (width === undefined || height === undefined || width <= 0 || height <= 0) return { ...DEFAULT_SLIDE_SIZE };
  return { widthEmu: width, heightEmu: height };
}

/** 解析 OOXML 关系文件。 */
export function parsePptxRelationships(xml: string | undefined): readonly PptxRelationship[] {
  if (xml === undefined) return [];
  const rows: PptxRelationship[] = [];
  for (const match of xml.matchAll(/<Relationship\b([^>]*)\/?>/gi)) {
    const attrs = match[1];
    const id = /(?:[A-Za-z_][\w.-]*:)?Id="([^"]+)"/i.exec(attrs)?.[1];
    const type = /(?:[A-Za-z_][\w.-]*:)?Type="([^"]+)"/i.exec(attrs)?.[1] ?? '';
    const target = /(?:[A-Za-z_][\w.-]*:)?Target="([^"]+)"/i.exec(attrs)?.[1];
    if (id !== undefined && target !== undefined) rows.push({ id, type, target });
  }
  return rows;
}

/** 把 `../media/image1.png` 这样的相对目标解析成 ZIP 内路径。 */
export function resolvePptxPartPath(baseDir: string, target: string): string {
  const cleanTarget = target.replaceAll('\\', '/');
  if (cleanTarget.startsWith('/')) return cleanTarget.replace(/^\/+/, '');
  const base = baseDir.replaceAll('\\', '/').split('/').filter(Boolean);
  for (const part of cleanTarget.split('/')) {
    if (part === '' || part === '.') continue;
    if (part === '..') base.pop();
    else base.push(part);
  }
  return base.join('/');
}

/** 解析幻灯片布局里的占位符坐标。 */
export function parsePptxLayoutPlaceholders(xml: string | undefined): ReadonlyMap<string, PptxPlaceholderBox> {
  const placeholders = new Map<string, PptxPlaceholderBox>();
  if (xml === undefined) return placeholders;
  for (const match of xml.matchAll(/<(\w+):(sp|pic|graphicFrame)\b(?=[\s/>])[^>]*>[\s\S]*?<\/\1:\2>/gi)) {
    const body = match[0];
    const phTag = /<(?:\w+:)?ph\b([^>]*)\/?>/i.exec(body)?.[1];
    if (phTag === undefined) continue;
    const type = /(?:[A-Za-z_][\w.-]*:)?type="([^"]+)"/i.exec(phTag)?.[1];
    const idx = /(?:[A-Za-z_][\w.-]*:)?idx="([^"]+)"/i.exec(phTag)?.[1];
    const box = parsePptxBox(body);
    const value: PptxPlaceholderBox = {
      ...(type === undefined ? {} : { type }),
      ...(idx === undefined ? {} : { idx }),
      ...(box === undefined ? {} : { box }),
    };
    if (idx !== undefined) placeholders.set(`idx:${idx}`, value);
    if (type !== undefined) placeholders.set(`type:${type}`, value);
  }
  return placeholders;
}

/** 解析 `a:rPr` / `a:defRPr` 的字符样式。 */
function parseRunStyle(xml: string): OfficeSlideTextStyle {
  const style: { -readonly [K in keyof OfficeSlideTextStyle]: OfficeSlideTextStyle[K] } = {};
  const tag = /<(?:\w+:)?(?:rPr|defRPr|endParaRPr)\b([^>]*)/i.exec(xml)?.[0] ?? '';
  const size = numberAttr(tag, 'sz');
  if (size !== undefined && size > 0) style.fontSizePt = size / 100;
  const bold = /(?:[A-Za-z_][\w.-]*:)?b="(?:1|true|on)"/i.test(tag);
  if (bold) style.bold = true;
  const italic = /(?:[A-Za-z_][\w.-]*:)?i="(?:1|true|on)"/i.test(tag);
  if (italic) style.italic = true;
  const underline = /(?:[A-Za-z_][\w.-]*:)?u="(?!none)[^"]+"/i.test(tag);
  if (underline) style.underline = true;
  const color = parseColor(xml);
  if (color !== undefined) style.color = color;
  const font = /<(?:\w+:)?latin\b[^>]*?(?:[A-Za-z_][\w.-]*:)?typeface="([^"]+)"/i.exec(xml)?.[1];
  if (font !== undefined && !font.startsWith('+')) style.fontFamily = font;
  return style;
}

/** 解析一段 `a:p` 的文本与样式。 */
function parseParagraphs(xml: string): OfficeSlideParagraph[] {
  const paragraphs: OfficeSlideParagraph[] = [];
  for (const match of xml.matchAll(/<(?:\w+:)?p\b(?=[\s/>])[^>]*>[\s\S]*?<\/(?:\w+:)?p>/gi)) {
    const body = match[0];
    let text = '';
    for (const run of body.matchAll(/<(\w+):(t|br)\b(?=[\s/>])[^>]*?(?:\/>|>([\s\S]*?)<\/\1:\2>)/g)) {
      if (run[2] === 'br') text += '\n';
      else text += decodeXml(run[3] ?? '');
    }
    const cleaned = text.trim();
    if (cleaned.length === 0) continue;
    const pPr = /<(?:\w+:)?pPr\b([^>]*)>/i.exec(body)?.[1] ?? '';
    const level = Math.max(0, Number(numberAttr(pPr, 'lvl') ?? 0));
    const alignment = /(?:[A-Za-z_][\w.-]*:)?algn="([^"]+)"/i.exec(pPr)?.[1]?.toLowerCase();
    const align = alignment === 'ctr' ? 'center' : alignment === 'r' ? 'right'
      : alignment === 'just' || alignment === 'dist' ? 'justify' : alignment === 'l' ? 'left' : undefined;
    const styleXml = /<(?:\w+:)?rPr\b[^>]*>[\s\S]*?<\/(?:\w+:)?rPr>/i.exec(body)?.[0]
      ?? /<(?:\w+:)?defRPr\b[^>]*>[\s\S]*?<\/(?:\w+:)?defRPr>/i.exec(body)?.[0] ?? '';
    const style = parseRunStyle(styleXml);
    const bullet = /<(?:\w+:)?(?:buChar|buAutoNum)\b/i.test(body);
    paragraphs.push({ text: cleaned, level, ...(align === undefined ? {} : { align }), ...(Object.keys(style).length === 0 ? {} : { style }), ...(bullet ? { bullet: true } : {}) });
  }
  return paragraphs;
}

/** 取 txBody 内容。 */
function textBodyOf(xml: string): string {
  return /<(?:\w+:)?txBody\b[^>]*>([\s\S]*?)<\/(?:\w+:)?txBody>/i.exec(xml)?.[1] ?? '';
}

/** 解析 `a:tbl`。 */
export function parsePptxTable(xml: string): OfficeSlideTable | undefined {
  const tbl = /<(?:\w+:)?tbl\b[^>]*>([\s\S]*?)<\/(?:\w+:)?tbl>/i.exec(xml)?.[1];
  if (tbl === undefined) return undefined;
  const columnWidths = [...tbl.matchAll(/<(?:\w+:)?gridCol\b[^>]*?(?:[A-Za-z_][\w.-]*:)?w="(\d+)"/gi)]
    .map((match) => Number(match[1]))
    .filter((width) => Number.isFinite(width) && width > 0);
  const rows: OfficeSlideTableRow[] = [];
  let rowIndex = 0;
  for (const rowMatch of tbl.matchAll(/<(?:\w+:)?tr\b([^>]*)>([\s\S]*?)<\/(?:\w+:)?tr>/gi)) {
    const height = numberAttr(rowMatch[1], 'h') ?? 342900;
    const cells: OfficeSlideTableCell[] = [];
    let column = 1;
    for (const cellMatch of rowMatch[2].matchAll(/<(?:\w+:)?tc\b([^>]*)>([\s\S]*?)<\/(?:\w+:)?tc>/gi)) {
      const span = Math.max(1, numberAttr(cellMatch[1], 'gridSpan') ?? 1);
      const rowSpan = Math.max(1, numberAttr(cellMatch[1], 'rowSpan') ?? 1);
      const paragraphs = parseParagraphs(textBodyOf(cellMatch[2]));
      const text = paragraphs.map((paragraph) => paragraph.text).join('\n');
      cells.push({
        row: rowIndex + 1, column, rowSpan, columnSpan: span, text,
        ...(paragraphs[0]?.style === undefined ? {} : { style: paragraphs[0].style }),
      });
      column += span;
    }
    rows.push({ heightEmu: height, cells });
    rowIndex += 1;
  }
  if (rows.length === 0) return undefined;
  const columns = Math.max(columnWidths.length, ...rows.map((row) => row.cells.reduce((max, cell) => Math.max(max, cell.column - 1 + cell.columnSpan), 0)));
  return { columnWidthsEmu: columnWidths, rows, columns: Math.max(1, columns) };
}

/** 形状上的纯文本。 */
export function slideShapeText(shape: OfficeSlideShape): string {
  if (shape.table !== undefined) {
    return shape.table.rows.map((row) => row.cells.map((cell) => cell.text).join('\t')).join('\n');
  }
  return shape.paragraphs.map((paragraph) => paragraph.text).join('\n');
}

/** 合并仿射映射（只支持缩放 + 平移）。 */
type BoxMapper = (box: OfficeSlideBox) => OfficeSlideBox;

function identityMapper(box: OfficeSlideBox): OfficeSlideBox {
  return box;
}

/** 从组合形状的 xfrm/chOff/chExt 得到子坐标到父坐标的映射。 */
function groupMapper(groupXml: string): BoxMapper {
  const xfrm = /<(?:\w+:)?xfrm\b[^>]*>([\s\S]*?)<\/(?:\w+:)?xfrm>/i.exec(groupXml)?.[1];
  if (xfrm === undefined) return identityMapper;
  const off = /<(?:\w+:)?off\b[^>]*>/i.exec(xfrm)?.[0] ?? '';
  const ext = /<(?:\w+:)?ext\b[^>]*>/i.exec(xfrm)?.[0] ?? '';
  const chOff = /<(?:\w+:)?chOff\b[^>]*>/i.exec(xfrm)?.[0] ?? '';
  const chExt = /<(?:\w+:)?chExt\b[^>]*>/i.exec(xfrm)?.[0] ?? '';
  const offX = numberAttr(off, 'x') ?? 0;
  const offY = numberAttr(off, 'y') ?? 0;
  const extW = numberAttr(ext, 'cx');
  const extH = numberAttr(ext, 'cy');
  const chX = numberAttr(chOff, 'x') ?? 0;
  const chY = numberAttr(chOff, 'y') ?? 0;
  const chW = numberAttr(chExt, 'cx');
  const chH = numberAttr(chExt, 'cy');
  const scaleX = extW !== undefined && chW !== undefined && chW > 0 ? extW / chW : 1;
  const scaleY = extH !== undefined && chH !== undefined && chH > 0 ? extH / chH : 1;
  return (box) => ({
    x: offX + (box.x - chX) * scaleX,
    y: offY + (box.y - chY) * scaleY,
    width: box.width * scaleX,
    height: box.height * scaleY,
    ...(box.rotation === undefined ? {} : { rotation: box.rotation }),
  });
}

/** 形状类型判定。 */
function shapeKind(tag: string, body: string): OfficeSlideShape['kind'] {
  if (tag === 'pic') return 'image';
  if (tag === 'cxnSp') return 'connector';
  if (tag === 'graphicFrame') return /<(?:\w+:)?tbl\b/i.test(body) ? 'table' : 'graphic';
  return 'shape';
}

class ShapeCollector {
  readonly shapes: OfficeSlideShape[] = [];

  constructor(private readonly options: PptxSlideLayoutOptions) {}

  collect(xml: string, mapper: BoxMapper = identityMapper): void {
    for (const match of xml.matchAll(/<(\w+):(sp|pic|graphicFrame|cxnSp|grpSp)\b(?=[\s/>])[^>]*>[\s\S]*?<\/\1:\2>/gi)) {
      const tag = match[2];
      const body = match[0];
      if (tag === 'grpSp') {
        const childMapper = groupMapper(body);
        this.collect(body, (box) => mapper(childMapper(box)));
        continue;
      }
      const shape = this.parseShape(tag, body, mapper);
      if (shape !== undefined) this.shapes.push(shape);
    }
  }

  private parseShape(tag: string, body: string, mapper: BoxMapper): OfficeSlideShape | undefined {
    const cNvPr = /<(?:\w+:)?cNvPr\b([^>]*)\/?>/i.exec(body)?.[1] ?? '';
    const id = /(?:[A-Za-z_][\w.-]*:)?id="(\d+)"/i.exec(cNvPr)?.[1];
    if (id === undefined) return undefined;
    const name = /(?:[A-Za-z_][\w.-]*:)?name="([^"]+)"/i.exec(cNvPr)?.[1];
    const phTag = /<(?:\w+:)?ph\b([^>]*)\/?>/i.exec(body)?.[1];
    const phType = phTag === undefined ? undefined : /(?:[A-Za-z_][\w.-]*:)?type="([^"]+)"/i.exec(phTag)?.[1];
    const phIdx = phTag === undefined ? undefined : /(?:[A-Za-z_][\w.-]*:)?idx="([^"]+)"/i.exec(phTag)?.[1];
    let box = parsePptxBox(body);
    if (box === undefined && (phIdx !== undefined || phType !== undefined)) {
      const inherited = (phIdx === undefined ? undefined : this.options.layoutPlaceholders?.get(`idx:${phIdx}`))
        ?? (phType === undefined ? undefined : this.options.layoutPlaceholders?.get(`type:${phType}`));
      box = inherited?.box;
    }
    const mappedBox = box === undefined ? undefined : mapper(box);
    const kind = shapeKind(tag, body);
    const table = kind === 'table' ? parsePptxTable(body) : undefined;
    const paragraphs = table === undefined ? parseParagraphs(textBodyOf(body)) : [];
    const fillXml = /<(?:\w+:)?spPr\b[^>]*>([\s\S]*?)<\/(?:\w+:)?spPr>/i.exec(body)?.[1];
    const fill = parseColor(fillXml);
    let image: OfficeSlideShape['image'];
    if (kind === 'image') {
      const embed = /<(?:\w+:)?blip\b[^>]*?(?:[A-Za-z_][\w.-]*:)?embed="([^"]+)"/i.exec(body)?.[1];
      const dataUrl = embed === undefined ? undefined : this.options.mediaByRelId?.get(embed);
      if (dataUrl !== undefined) image = { dataUrl, ...(name === undefined ? {} : { alt: name }) };
    }
    const text = table === undefined ? paragraphs.map((paragraph) => paragraph.text).join('\n') : slideShapeText({
      id, kind, paragraphs, table, fingerprint: '',
    });
    return {
      id,
      ...(name === undefined ? {} : { name }),
      kind,
      ...(mappedBox === undefined ? {} : { box: mappedBox }),
      paragraphs,
      ...(table === undefined ? {} : { table }),
      ...(image === undefined ? {} : { image }),
      ...(fill === undefined ? {} : { fill }),
      ...(mappedBox?.rotation === undefined ? {} : { rotation: mappedBox.rotation }),
      fingerprint: textFingerprint(text),
    };
  }
}

/** 给没有坐标的形状分配可点击的兜底位置（从 0.5in 起向下排列）。 */
function assignFallbackBoxes(shapes: readonly OfficeSlideShape[], widthEmu: number, heightEmu: number): OfficeSlideShape[] {
  let cursor = 457200;
  return shapes.map((shape) => {
    if (shape.box !== undefined) return shape;
    const width = Math.max(914400, widthEmu - 914400);
    const lines = shape.table === undefined ? Math.max(1, shape.paragraphs.length) : Math.max(1, shape.table.rows.length);
    const height = Math.min(Math.max(342900, lines * 285750 + 171450), Math.max(342900, heightEmu - cursor));
    const box: OfficeSlideBox = { x: 457200, y: cursor, width, height };
    cursor = Math.min(heightEmu - 228600, cursor + height + 91440);
    return { ...shape, box };
  });
}

/**
 * 解析一页幻灯片的真实版面。
 * @param xml - `ppt/slides/slideN.xml`。
 * @param options - 幻灯片尺寸、占位符继承与图片映射。
 */
export function parsePptxSlideLayout(xml: string, options: PptxSlideLayoutOptions = {}): OfficeSlideLayout {
  const widthEmu = options.widthEmu ?? DEFAULT_SLIDE_SIZE.widthEmu;
  const heightEmu = options.heightEmu ?? DEFAULT_SLIDE_SIZE.heightEmu;
  const bg = /<(?:\w+:)?bg\b[\s\S]*?<\/(?:\w+:)?bg>/i.exec(xml)?.[0];
  const background = parseColor(bg);
  const collector = new ShapeCollector(options);
  collector.collect(xml);
  return {
    slideNumber: options.slideNumber ?? 1,
    widthEmu,
    heightEmu,
    ...(background === undefined ? {} : { background }),
    shapes: assignFallbackBoxes(collector.shapes, widthEmu, heightEmu),
  };
}

/** 点是否在框内（含边界）。 */
function contains(box: OfficeSlideBox, x: number, y: number): boolean {
  return x >= box.x && x <= box.x + box.width && y >= box.y && y <= box.y + box.height;
}

/** 根据点求表格单元格。 */
export function tableCellAt(shape: OfficeSlideShape, x: number, y: number): OfficeSlideTableCell | undefined {
  const table = shape.table;
  const box = shape.box;
  if (table === undefined || box === undefined) return undefined;
  const widths = table.columnWidthsEmu.length >= table.columns
    ? table.columnWidthsEmu
    : Array.from({ length: table.columns }, () => box.width / table.columns);
  const heights = table.rows.map((row) => row.heightEmu > 0 ? row.heightEmu : box.height / table.rows.length);
  const localX = x - box.x;
  const localY = y - box.y;
  let column = 0;
  let cursor = 0;
  for (const width of widths) {
    if (localX <= cursor + width) break;
    cursor += width;
    column += 1;
  }
  let row = 0;
  cursor = 0;
  for (const height of heights) {
    if (localY <= cursor + height) break;
    cursor += height;
    row += 1;
  }
  for (const tableRow of table.rows) {
    for (const cell of tableRow.cells) {
      if (row + 1 >= cell.row && row + 1 < cell.row + cell.rowSpan
        && column + 1 >= cell.column && column + 1 < cell.column + cell.columnSpan) {
        return cell;
      }
    }
  }
  return undefined;
}

/**
 * 在真实版面上命中元素。
 *
 * 后绘制的元素在上层；重叠时返回最上层（与 PowerPoint z 序一致）。表格进一步
 * 定位到单元格。没有外框的元素不参与命中。
 */
export function hitTestSlideLayout(layout: OfficeSlideLayout, xEmu: number, yEmu: number): OfficeSlideHit | undefined {
  for (let index = layout.shapes.length - 1; index >= 0; index -= 1) {
    const shape = layout.shapes[index];
    if (shape.box === undefined || !contains(shape.box, xEmu, yEmu)) continue;
    const cell = shape.kind === 'table' ? tableCellAt(shape, xEmu, yEmu) : undefined;
    const anchor = pptxShapeAnchor(layout.slideNumber, shape.id, cell === undefined ? undefined : { row: cell.row, column: cell.column });
    const text = cell?.text ?? slideShapeText(shape);
    return {
      shape,
      ...(cell === undefined ? {} : { cell }),
      anchor,
      text,
      fingerprint: textFingerprint(text),
    };
  }
  return undefined;
}

/** EMU 长度转 px。 */
export function emuToPx(value: number): number {
  return value / EMU_PER_PX;
}
