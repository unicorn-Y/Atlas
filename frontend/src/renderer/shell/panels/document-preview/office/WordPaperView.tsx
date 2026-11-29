/**
 * Word 纸张版式视图：真实纸张尺寸/页边距/分栏 + 缩放 + 段落样式。
 *
 * 分页由 {@link paginateWordDocument} 估算，渲染层不再拆分文本；因此页面上
 * 永远是完整段落，不会出现“半行字”这种比版式误差更糟的结果。估算与实际
 * 字体度量不一致时允许页面轻微伸长。
 */
import { localizeTable, t } from '../../../../services/i18n';
import { useMemo, useState, type CSSProperties, type ReactNode } from 'react';
import type { CiteToChat, DocumentCitation } from '../document/contract';
import { ZoomViewport } from '../zoom/ZoomViewport';
import { FIT_WIDTH, type ZoomPreference } from '../zoom/types';
import type { OfficeBlock, OfficeParagraphBlock, OfficeTableBlock, OfficeTextDocument } from './extract';
import { pageContentSize, paginateWordDocument, twipsToPx, type WordPage } from './word';

/** 每个文档记住自己的缩放偏好。 */
const zoomByPath = new Map<string, ZoomPreference>();

const ZOOM_LABELS = localizeTable({
  controls: 'Word 缩放', out: '缩小', into: '放大', fitWidth: '适应宽度', reset: '重置为 100%',
  value: (percent: number) => `${percent}%`,
});

const WORD_FONT = '"Calibri", "Aptos", "Microsoft YaHei", "Noto Sans CJK SC", "Times New Roman", serif';

export interface WordPaperViewProps {
  readonly path: string;
  readonly document: OfficeTextDocument;
  readonly onCiteToChat?: CiteToChat;
  readonly activeAnchor?: string;
}

function citationFor(path: string, block: OfficeBlock): DocumentCitation {
  return {
    kind: 'text-selection',
    path,
    anchor: block.anchor,
    selection: block.kind === 'table' ? block.rows.map((row) => row.join('\t')).join('\n') : block.text,
  };
}

function paragraphStyle(block: OfficeParagraphBlock): CSSProperties {
  const format = block.format;
  const heading = block.heading ?? format?.heading;
  const fontSizePt = format?.fontSizePt ?? (heading === 1 ? 20 : heading === 2 ? 16 : heading === 3 ? 14 : 11);
  const style: CSSProperties = {
    fontSize: `${(fontSizePt * 96) / 72}px`,
    fontWeight: format?.bold === true || (format?.bold === undefined && heading !== undefined && heading <= 3) ? 600 : 400,
    fontStyle: format?.italic === true ? 'italic' : 'normal',
    color: format?.color ?? '#1f2328',
    textAlign: format?.align ?? 'left',
    lineHeight: format?.lineHeight ?? 1.25,
    marginTop: `${(format?.spaceBeforeTwips ?? 0) / 15}px`,
    marginBottom: `${(format?.spaceAfterTwips ?? (heading === undefined ? 4 : 8)) / 15}px`,
    marginLeft: `${(format?.indentLeftTwips ?? 0) / 15}px`,
    textIndent: `${(format?.indentFirstLineTwips ?? 0) / 15}px`,
    textDecoration: format?.underline === true ? 'underline' : 'none',
    whiteSpace: 'pre-wrap',
    overflowWrap: 'break-word',
  };
  return style;
}

function BlockView({ path, block, active, onCiteToChat }: {
  readonly path: string;
  readonly block: OfficeBlock;
  readonly active: boolean;
  readonly onCiteToChat?: CiteToChat;
}): ReactNode {
  const cite = onCiteToChat === undefined ? undefined : () => { onCiteToChat(citationFor(path, block)); };
  const highlight = active ? 'rounded-sm bg-[#fff3bf] ring-1 ring-[#e8b931]' : '';
  if (block.kind === 'table') {
    const table = block as OfficeTableBlock;
    const totalWidth = table.columnWidthsTwips?.reduce((sum, width) => sum + width, 0) ?? 0;
    return <div className="group relative my-2" data-office-anchor={table.anchor} data-office-block="table">
      <div className="overflow-x-auto">
        <table className="w-full border-collapse text-[10.5pt]" style={{ fontFamily: WORD_FONT }}>
          {totalWidth > 0 && <colgroup>{table.columnWidthsTwips?.map((width, index) => <col key={index} style={{ width: `${(width / totalWidth) * 100}%` }} />)}</colgroup>}
          <tbody>
            {table.rows.map((row, rowIndex) => <tr key={rowIndex}>
              {row.map((cell, cellIndex) => <td key={cellIndex}
                className={cnCell(table.headerRow === true && rowIndex === 0)}
                style={{ border: '1px solid #8a8f98', padding: '2px 5px', verticalAlign: 'top', whiteSpace: 'pre-wrap', overflowWrap: 'break-word' }}>
                {cell}
              </td>)}
            </tr>)}
          </tbody>
        </table>
      </div>
      {cite !== undefined && <CiteButton label={t("引用此表格")} onClick={cite} />}
    </div>;
  }
  const style = paragraphStyle(block);
  const className = `group relative my-0.5 ${highlight}`;
  const content = block.text;
  const heading = block.heading;
  return <div className={className} data-office-anchor={block.anchor} data-office-block="paragraph" style={style}>
    {heading !== undefined ? <span className="font-semibold">{content}</span> : content}
    {cite !== undefined && <CiteButton label={t("引用此段落")} onClick={cite} />}
  </div>;
}

/** 表格表头单元格的浅色底。 */
function cnCell(header: boolean): string {
  return header ? 'bg-[#eef2f7] font-semibold' : '';
}

function CiteButton({ label, onClick }: { readonly label: string; readonly onClick: () => void }): ReactNode {
  return <button type="button" title={label} onClick={(event) => { event.stopPropagation(); onClick(); }}
    className="absolute -right-1 top-0 hidden -translate-y-1/2 rounded border border-line bg-white px-1 py-0.5 text-[9px] text-fg-3 shadow-sm hover:text-brand group-hover:block">
    {label}
  </button>;
}

function PageView({ page, path, activeAnchor, onCiteToChat }: {
  readonly page: WordPage;
  readonly path: string;
  readonly activeAnchor?: string;
  readonly onCiteToChat?: CiteToChat;
}): ReactNode {
  const setup = page.setup;
  const widthPx = twipsToPx(setup.widthTwips);
  const heightPx = twipsToPx(setup.heightTwips);
  const content = pageContentSize(setup);
  return <article data-office-page={page.number} data-office-section={page.section}
    className="relative box-border bg-white text-[#1f2328] shadow-[0_1px_3px_rgba(15,23,42,0.18),0_8px_24px_rgba(15,23,42,0.12)]"
    style={{
      width: `${widthPx}px`, minHeight: `${heightPx}px`, fontFamily: WORD_FONT,
      paddingTop: `${twipsToPx(setup.marginTopTwips)}px`,
      paddingRight: `${twipsToPx(setup.marginRightTwips)}px`,
      paddingBottom: `${twipsToPx(setup.marginBottomTwips)}px`,
      paddingLeft: `${twipsToPx(setup.marginLeftTwips)}px`,
      boxSizing: 'border-box',
    }}>
    <div className="flex" style={{ gap: `${twipsToPx(setup.columnSpaceTwips)}px` }}>
      {page.columns.map((column, index) => <div key={index} style={{ width: `${content.columnWidthPx}px`, minHeight: `${content.heightPx}px` }}
        data-office-column={index + 1}>
        {column.map((block, blockIndex) => <BlockView key={`${block.anchor ?? blockIndex}`} path={path} block={block}
          active={activeAnchor !== undefined && block.anchor === activeAnchor} onCiteToChat={onCiteToChat} />)}
      </div>)}
    </div>
    <div className="pointer-events-none absolute inset-x-0 text-center text-[9pt] text-[#7a8089]"
      style={{ bottom: `${Math.max(6, twipsToPx(setup.footerTwips) / 2)}px` }}>
      {page.number}
    </div>
  </article>;
}

/**
 * Word 纸张版式预览。
 * @param props - 解析后的文档、路径与引用回调。
 */
export function WordPaperView({ path, document, onCiteToChat, activeAnchor }: WordPaperViewProps): ReactNode {
  const [preference, setPreference] = useState<ZoomPreference>(() => zoomByPath.get(path) ?? FIT_WIDTH);
  const [renderZoom, setRenderZoom] = useState(1);
  const pages = useMemo(() => paginateWordDocument(document), [document]);
  const intrinsicWidth = useMemo(() => {
    const widths = (document.sections ?? []).map((section) => twipsToPx(section.setup.widthTwips));
    return widths.length > 0 ? Math.max(...widths) : undefined;
  }, [document.sections]);
  const setPreferenceAndRemember = (next: ZoomPreference): void => {
    zoomByPath.set(path, next);
    setPreference(next);
  };
  return <ZoomViewport preference={preference} intrinsicWidth={intrinsicWidth} horizontalInset={32}
    labels={ZOOM_LABELS} onPreference={setPreferenceAndRemember} onRenderZoom={setRenderZoom}>
    <div className="flex flex-col items-center gap-4 py-4" data-office-paper>
      {pages.map((page) => <div key={page.number} style={{ zoom: renderZoom } as CSSProperties}>
        <PageView page={page} path={path} activeAnchor={activeAnchor} onCiteToChat={onCiteToChat} />
      </div>)}
      <p className="m-0 pb-2 text-[10.5px] text-fg-3">
        {t(`纸张版式为近似分页：${pages.length} 页；复杂浮动对象或超长表格可能轻微溢出一页。`)}
      </p>
    </div>
  </ZoomViewport>;
}
