/**
 * 单页幻灯片画布：按真实版面坐标绝对定位形状，支持点选形状与表格单元格。
 *
 * 命中测试由 {@link hitTestSlideLayout} 完成（坐标换算到 EMU），而不是依赖
 * DOM 事件冒泡，因此重叠形状总能选中视觉最上层，表格也能精确到 R/C。
 */
import { t } from '../../../../services/i18n';
import type { CSSProperties, ReactNode } from 'react';
import type { OfficeSlide, OfficeSlideElement } from './extract';
import type { OfficeSlideHit, OfficeSlideParagraph, OfficeSlideShape, OfficeSlideTable } from './slides';
import { EMU_PER_PX, emuToPx, hitTestSlideLayout } from './slides';

export interface SlideCitation {
  readonly slideElementId?: string;
  readonly tableCell?: { readonly row: number; readonly column: number };
  readonly fingerprint: string;
  readonly selection?: string;
  readonly anchor?: string;
  readonly slideNumber: number;
}

export interface SlideCanvasProps {
  readonly slide: OfficeSlide;
  /** 目标显示缩放；底层按 1:1 px 渲染后整体缩放。 */
  readonly scale?: number;
  readonly interactive?: boolean;
  readonly activeAnchor?: string;
  readonly onSelect?: (hit: OfficeSlideHit, citation: SlideCitation) => void;
}

const SLIDE_FONT = '"Aptos", "Calibri", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif';

function shapeBackground(shape: OfficeSlideShape): string | undefined {
  if (shape.kind === 'image' || shape.kind === 'table') return undefined;
  return shape.fill;
}

function paragraphStyle(paragraph: OfficeSlideParagraph): CSSProperties {
  const style = paragraph.style;
  const size = style?.fontSizePt ?? 18;
  return {
    fontSize: `${(size * 96) / 72}px`,
    fontWeight: style?.bold === true ? 700 : 400,
    fontStyle: style?.italic === true ? 'italic' : 'normal',
    textDecoration: style?.underline === true ? 'underline' : 'none',
    color: style?.color ?? '#20242a',
    textAlign: paragraph.align ?? 'left',
    lineHeight: 1.15,
    margin: 0,
    paddingLeft: `${paragraph.level * 18}px`,
    whiteSpace: 'pre-wrap',
    overflowWrap: 'break-word',
  };
}

function ShapeContent({ shape, activeAnchor }: { readonly shape: OfficeSlideShape; readonly activeAnchor?: string }): ReactNode {
  if (shape.kind === 'image' && shape.image !== undefined) {
    return <img src={shape.image.dataUrl} alt={shape.image.alt ?? ''} draggable={false}
      style={{ width: '100%', height: '100%', objectFit: 'contain' }} />;
  }
  if (shape.kind === 'table' && shape.table !== undefined) return <TableContent table={shape.table} activeAnchor={activeAnchor} />;
  return <div style={{ width: '100%', height: '100%', padding: '4px 7px', boxSizing: 'border-box', overflow: 'hidden' }}>
    {shape.paragraphs.length === 0 && shape.kind === 'graphic'
      ? <span style={{ color: '#7a8089', fontSize: '11px' }}>{t("图表 / SmartArt（预览不栅格化）")}</span>
      : shape.paragraphs.map((paragraph, index) => <p key={index} style={paragraphStyle(paragraph)}>
        {paragraph.bullet === true ? '• ' : ''}{paragraph.text}
      </p>)}
  </div>;
}

/** 计算 HTML 表格的每个格子，跳过被 rowSpan 覆盖的格子。 */
function TableContent({ table, activeAnchor }: { readonly table: OfficeSlideTable; readonly activeAnchor?: string }): ReactNode {
  const widths = table.columnWidthsEmu.length >= table.columns
    ? table.columnWidthsEmu
    : Array.from({ length: table.columns }, () => 914400);
  const totalWidth = widths.reduce((sum, width) => sum + width, 0) || 1;
  const occupied = new Set<string>();
  const rows: ReactNode[] = [];
  for (let rowIndex = 0; rowIndex < table.rows.length; rowIndex += 1) {
    const row = table.rows[rowIndex];
    const cells: ReactNode[] = [];
    for (let column = 1; column <= table.columns; column += 1) {
      if (occupied.has(`${rowIndex}:${column}`)) continue;
      const cell = row.cells.find((item) => item.column === column);
      if (cell === undefined) {
        cells.push(<td key={`e${column}`} style={{ border: '1px solid #8a8f98' }} />);
        continue;
      }
      for (let dr = 0; dr < cell.rowSpan; dr += 1) {
        for (let dc = 0; dc < cell.columnSpan; dc += 1) occupied.add(`${rowIndex + dr}:${column + dc}`);
      }
      const style = cell.style;
      const selected = activeAnchor !== undefined && activeAnchor.includes(`/table:R${cell.row}C${cell.column}`);
      cells.push(<td key={`c${column}`} data-pptx-cell={`R${cell.row}C${cell.column}`}
        colSpan={cell.columnSpan > 1 ? cell.columnSpan : undefined}
        rowSpan={cell.rowSpan > 1 ? cell.rowSpan : undefined}
        style={{
          border: '1px solid #8a8f98', padding: '2px 4px', verticalAlign: 'top',
          fontSize: `${((style?.fontSizePt ?? 12) * 96) / 72}px`,
          fontWeight: style?.bold === true ? 700 : 400,
          color: style?.color ?? '#20242a',
          background: selected ? '#e8f0ff' : undefined,
          whiteSpace: 'pre-wrap', overflowWrap: 'break-word',
        }}>{cell.text}</td>);
    }
    rows.push(<tr key={rowIndex} style={{ height: `${emuToPx(row.heightEmu)}px` }}>{cells}</tr>);
  }
  return <table style={{ width: '100%', height: '100%', borderCollapse: 'collapse', tableLayout: 'fixed' }}>
    <colgroup>{widths.map((width, index) => <col key={index} style={{ width: `${(width / totalWidth) * 100}%` }} />)}</colgroup>
    <tbody>{rows}</tbody>
  </table>;
}

function ShapeBox({ shape, index, activeAnchor }: { readonly shape: OfficeSlideShape; readonly index: number; readonly activeAnchor?: string }): ReactNode {
  const box = shape.box;
  if (box === undefined) return null;
  const shapeAnchor = `shape:${shape.id}`;
  const selected = activeAnchor !== undefined && (activeAnchor === shapeAnchor || activeAnchor.includes(`/shape:${shape.id}`));
  const style: CSSProperties = {
    position: 'absolute',
    left: `${emuToPx(box.x)}px`,
    top: `${emuToPx(box.y)}px`,
    width: `${emuToPx(box.width)}px`,
    height: `${emuToPx(box.height)}px`,
    background: shapeBackground(shape),
    zIndex: index + 1,
    ...(box.rotation === undefined ? {} : { transform: `rotate(${box.rotation}deg)` }),
    ...(selected ? { outline: '2px solid #4f7cff', outlineOffset: '1px' } : {}),
  };
  return <div key={shape.id} style={style} data-pptx-shape={shape.id} data-pptx-anchor={shapeAnchor}>
    <ShapeContent shape={shape} activeAnchor={activeAnchor} />
  </div>;
}

function clampScale(scale: number): number {
  return Number.isFinite(scale) && scale > 0 ? scale : 1;
}

/**
 * 渲染一页幻灯片。
 * @param props - 幻灯片、缩放与点选回调。
 */
export function SlideCanvas({ slide, scale = 1, interactive = false, activeAnchor, onSelect }: SlideCanvasProps): ReactNode {
  const layout = slide.layout;
  if (layout === undefined) {
    return <div className="rounded-xl border border-line bg-white p-4 text-[#20242a]" data-office-slide={slide.number}>
      <h3 className="m-0 text-[15px]">{t(`第 ${slide.number} 页 · ${slide.title}`)}</h3>
      {slide.lines.map((line, index) => <p key={index} className="m-0 mt-1 text-[13px]" style={{ paddingLeft: `${line.level * 18}px` }}>{line.text}</p>)}
    </div>;
  }
  const safeScale = clampScale(scale);
  const widthPx = emuToPx(layout.widthEmu);
  const heightPx = emuToPx(layout.heightEmu);
  return <div data-pptx-canvas={slide.number} data-pptx-canvas-width={Math.round(widthPx * safeScale)}
    style={{ width: `${widthPx * safeScale}px`, height: `${heightPx * safeScale}px`, position: 'relative', overflow: 'hidden' }}>
    <div data-pptx-slide-surface={slide.number}
      style={{
        width: `${widthPx}px`, height: `${heightPx}px`, position: 'absolute', left: 0, top: 0,
        transform: `scale(${safeScale})`, transformOrigin: '0 0',
        background: layout.background ?? '#ffffff', fontFamily: SLIDE_FONT,
      }}
      onClick={interactive ? (event) => {
        const surface = event.currentTarget;
        const bounds = surface.getBoundingClientRect();
        const xEmu = ((event.clientX - bounds.left) / safeScale) * EMU_PER_PX;
        const yEmu = ((event.clientY - bounds.top) / safeScale) * EMU_PER_PX;
        const hit = hitTestSlideLayout(layout, xEmu, yEmu);
        if (hit === undefined) return;
        onSelect?.(hit, {
          slideElementId: hit.shape.id,
          ...(hit.cell === undefined ? {} : { tableCell: { row: hit.cell.row, column: hit.cell.column } }),
          fingerprint: hit.fingerprint,
          selection: hit.text,
          anchor: hit.anchor,
          slideNumber: slide.number,
        });
      } : undefined}>
      {layout.shapes.map((shape, index) => <ShapeBox key={shape.id} shape={shape} index={index} activeAnchor={activeAnchor} />)}
    </div>
  </div>;
}

/** 把旧的元素按钮转成版面形状列表（供详情栏使用）。 */
export function slideElementShapes(slide: OfficeSlide): readonly OfficeSlideShape[] {
  return slide.layout?.shapes ?? [];
}

/** 旧元素列表（ODP/无版面时）。 */
export function legacySlideElements(slide: OfficeSlide): readonly OfficeSlideElement[] {
  return slide.elements;
}
