import { t } from '../../../../services/i18n';
/**
 * 纯文本预览：分页渲染、行号、行高亮、二进制/大文件守卫、截断提示。
 *
 * 分页与行窗口的数学在 `lines.ts`，二进制嗅探与截断在 `guards.ts`；
 * 这个文件只负责状态与画法。
 */
import { ChevronLeft, ChevronRight, WrapText } from 'lucide-react';
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import type { DocumentBodyProps } from '../document/contract';
import { cn } from '../../../../ui/cn';
import { UnviewableBody } from '../components/UnviewableBody';
import { CitationButton } from '../components/CitationButton';
import { MAX_CITATION_SELECTION } from '../document/citation';
import { previewSelection } from '../document/selection';
import {
  binaryNotice,
  clipText,
  largeFileNotice,
  MAX_TEXT_BYTES,
  resolveTextContent,
  truncationNotice,
} from './guards';
import {
  DEFAULT_PAGE_LINES,
  formatLineNumber,
  gutterWidth,
  lineCountOf,
  pageIndexForLine,
  pageWindow,
  paginateText,
} from './lines';

/** 文本预览的额外输入。 */
export interface TextPreviewProps extends DocumentBodyProps {
  /** 每页行数，默认 {@link DEFAULT_PAGE_LINES}。 */
  readonly pageLines?: number;
  /** 1 起、闭区间的多行定位范围。 */
  readonly lineRanges?: readonly { readonly start: number; readonly end: number }[];
}

/**
 * 渲染分页文本。
 * @param props - 文档内容、高亮行与可选页大小。
 * @returns 带行号与页导航的文本视图。
 */
export function TextPreview({ path, definition, content, highlightLine, lineRanges = [], onClose, onCiteToChat, pageLines = DEFAULT_PAGE_LINES }: TextPreviewProps): ReactNode {
  const resolved = useMemo(() => resolveTextContent(content), [content]);
  const [wrap, setWrap] = useState(definition.wrap !== false);
  const [pageIndex, setPageIndex] = useState(() => pageIndexForLine(highlightLine ?? 1, pageLines));
  const bodyRef = useRef<HTMLPreElement | null>(null);

  const clipped = useMemo(() => clipText(resolved.text, MAX_TEXT_BYTES), [resolved.text]);
  const totalLines = useMemo(() => lineCountOf(clipped.text), [clipped.text]);
  const pages = useMemo(() => paginateText(clipped.text, pageLines), [clipped.text, pageLines]);
  const pageCount = Math.max(1, pages.length);
  const safePage = Math.min(pageIndex, pageCount - 1);
  const page = pages[safePage];
  const window = pageWindow(totalLines, safePage, pageLines);
  const gutter = gutterWidth(totalLines);
  const truncated = resolved.truncated || clipped.clipped;
  const notice = truncationNotice(truncated);
  const large = largeFileNotice(resolved.totalBytes ?? 0);

  useEffect(() => {
    if (highlightLine === undefined) return;
    setPageIndex(pageIndexForLine(highlightLine, pageLines));
  }, [highlightLine, pageLines]);

  useEffect(() => {
    if (highlightLine === undefined) return;
    const row = bodyRef.current?.querySelector(`[data-textpreview-line="${highlightLine}"]`);
    if (row instanceof HTMLElement && typeof row.scrollIntoView === 'function') {
      row.scrollIntoView({ block: 'center' });
    }
  }, [highlightLine, lineRanges, safePage, clipped.text]);

  if (resolved.binary) {
    return <UnviewableBody path={path} reason={binaryNotice()} onClose={onClose} />;
  }

  const cite = onCiteToChat === undefined ? undefined : (): void => {
    const selection = previewSelection(bodyRef.current);
    if (selection !== undefined) {
      onCiteToChat({
        kind: 'text-selection',
        path,
        selection: selection.text.slice(0, MAX_CITATION_SELECTION),
        lines: selection.lines === undefined ? undefined : [selection.lines[0] - 1, selection.lines[1] - 1],
      });
      return;
    }
    const first = Math.max(1, window.offset);
    const last = Math.max(first, window.offset + Math.max(0, window.lines - 1));
    onCiteToChat({ kind: 'text-lines', path, lines: [first - 1, last - 1] });
  };

  return <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-textpreview>
    <div className="flex shrink-0 items-center gap-1.5 border-b border-line px-2.5 py-1.5 text-[11.5px] text-fg-3">
      <span className="min-w-0 flex-1 truncate font-mono">{path}</span>
      <CitationButton onClick={cite} title={t("引用选中文本或当前页到对话")} />
      {notice !== undefined && <span className="shrink-0 rounded bg-warn-soft px-1.5 py-0.5 text-[10.5px] text-fg-2" title={notice}>{t(`已截断`)}</span>}
      <span className="shrink-0 tabular-nums">{totalLines === 0 ? t("空文件") : t(`行 ${window.offset}–${window.offset + Math.max(0, window.lines - 1)} / ${totalLines}`)}</span>
      <button type="button" aria-label={t("上一页")} title={t("上一页")} disabled={safePage <= 0} onClick={() => setPageIndex((value) => Math.max(0, value - 1))}
        className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><ChevronLeft size={12} /></button>
      <span className="shrink-0 tabular-nums">{safePage + 1} / {pageCount}</span>
      <button type="button" aria-label={t("下一页")} title={t("下一页")} disabled={safePage >= pageCount - 1} onClick={() => setPageIndex((value) => Math.min(pageCount - 1, value + 1))}
        className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><ChevronRight size={12} /></button>
      <button type="button" aria-label={t("切换自动换行")} aria-pressed={wrap} title={t("切换自动换行")} onClick={() => setWrap((value) => !value)}
        className={cn('grid size-6 place-items-center rounded hover:bg-hover', wrap ? 'bg-selected text-fg' : 'text-fg-3 hover:text-fg')}><WrapText size={12} /></button>
    </div>
    {(notice !== undefined || large !== undefined) && <p className="m-0 shrink-0 border-b border-line bg-sunken px-3 py-1 text-[11px] text-fg-3">{notice ?? large}</p>}
    {page === undefined
      ? <p className="m-0 p-4 text-[12.5px] text-fg-3">{t(`文件是空的。`)}</p>
      : <pre ref={bodyRef} className="m-0 min-h-0 flex-1 overflow-auto bg-code py-2 font-mono text-[12px] leading-[1.6] text-fg-2">
        {page.text.split('\n').map((text, index) => {
          const number = page.offset + index;
          const active = number === highlightLine || lineRanges.some((range) => number >= range.start && number <= range.end);
          return <div key={number} data-textpreview-row={number} className={cn('flex', active && 'bg-brand-soft')}>
            <span aria-hidden className="sticky left-0 shrink-0 select-none bg-code px-2 text-right text-fg-3" style={{ width: `${gutter + 2}ch` }}>{formatLineNumber(number, gutter)}</span>
            <span data-textpreview-line={number} className={cn('min-w-0 flex-1 pl-2 pr-4 text-fg-2', active && 'text-fg shadow-[inset_2px_0_0_var(--brand)]')}
              style={{ whiteSpace: wrap ? 'pre-wrap' : 'pre', overflowWrap: wrap ? 'anywhere' : 'normal' }}>{text.length === 0 ? '\u00a0' : text}</span>
          </div>;
        })}
      </pre>}
  </div>;
}
