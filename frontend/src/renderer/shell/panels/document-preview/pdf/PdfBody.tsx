import { localizeTable, t } from '../../../../services/i18n';
/**
 * PDF 阅读器：逐页懒渲染、缩放、文本层、进度与取消。
 *
 * 大 PDF 保护：
 * - 只有进入视口附近的页面才会真正栅格化（页面占位保留比例，滚动条稳定）；
 * - 工具栏持续显示“已渲染 N / 总页数”，随时可以“停止渲染”；
 * - 缩放只在手势稳定后重新栅格化，捏合过程中用 CSS 缩放已有的位图。
 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { CircleStop, Play, RotateCcw } from 'lucide-react';
import { cn } from '../../../../ui/cn';
import type { DocumentBodyProps } from '../document/contract';
import { parseDocumentAnchor } from '../document/anchors';
import { documentViewerStore, useDocumentViewerAnchor } from '../document/viewerStore';
import { UnviewableBody } from '../components/UnviewableBody';
import { CitationButton } from '../components/CitationButton';
import { LoadingIndicator } from '../components/LoadingIndicator';
import { ProgressBar } from '../components/ProgressBar';
import { ZoomViewport } from '../zoom/ZoomViewport';
import { FIT_WIDTH, type ZoomPreference } from '../zoom/types';
import { openPdf, type PdfDocument, type PdfLoadProgress } from './runtime';
import { PdfWorkerFailure } from './errors';
import { PdfPage } from './PdfPage';

/** 一次最多创建多少页占位；超过时明确降级而不是把 DOM 撑爆。 */
export const MAX_PDF_PAGES = 4_000;

/** 每个文档的缩放偏好；同一会话里重开文件保持上次视图。 */
const zoomByPath = new Map<string, ZoomPreference>();

type LoadState =
  | { readonly kind: 'loading'; readonly data: Uint8Array; readonly progress?: PdfLoadProgress }
  | { readonly kind: 'failed'; readonly data: Uint8Array; readonly error: unknown }
  | { readonly kind: 'loaded'; readonly data: Uint8Array; readonly document: PdfDocument };

const ZOOM_LABELS = localizeTable({
  controls: 'PDF 缩放', out: '缩小', into: '放大', fitWidth: '适应宽度', reset: '重置为 100%',
  value: (percent: number) => `${percent}%`,
});

/**
 * PDF 预览主体。
 * @param props - 文件字节与引用回调。
 * @returns 带缩放与进度的阅读器，或明确错误。
 */
export function PdfBody({ path, content, onCiteToChat }: DocumentBodyProps): ReactNode {
  const data = content.kind === 'bytes' ? content.data : undefined;
  const [state, setState] = useState<LoadState>();
  const [attempt, setAttempt] = useState(0);
  const [preference, setPreference] = useState<ZoomPreference>(() => zoomByPath.get(path) ?? FIT_WIDTH);
  const [renderZoom, setRenderZoom] = useState(1);
  const [currentPage, setCurrentPage] = useState(1);
  const [rendered, setRendered] = useState<ReadonlySet<number>>(() => new Set());
  const [paused, setPaused] = useState(false);
  const [pageWidth, setPageWidth] = useState<number>();
  const settleTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const viewport = useRef<HTMLDivElement | null>(null);
  const viewerAnchor = useDocumentViewerAnchor(path);
  // 页面共享一个生命周期信号：中止/换文档时统一取消所有在途渲染。
  const pageLifetime = useMemo(() => new AbortController(), [data, attempt]);
  useEffect(() => () => { pageLifetime.abort(); }, [pageLifetime]);

  useEffect(() => { zoomByPath.set(path, preference); }, [path, preference]);

  useEffect(() => {
    if (viewerAnchor === undefined) return;
    const parsed = parseDocumentAnchor(viewerAnchor);
    if (parsed?.kind !== 'pdf') return;
    setCurrentPage(parsed.page);
    const timer = requestAnimationFrame(() => {
      const page = [...(viewport.current?.querySelectorAll<HTMLElement>('[data-pdf-page]') ?? [])]
        .find((element) => element.dataset.pdfPage === String(parsed.page));
      page?.scrollIntoView({ block: 'start', behavior: 'smooth' });
    });
    return () => { cancelAnimationFrame(timer); };
  }, [viewerAnchor]);

  useEffect(() => {
    if (data === undefined) return;
    const lifetime = new AbortController();
    setState({ kind: 'loading', data });
    setRendered(new Set());
    setCurrentPage(1);
    const session = openPdf(data, lifetime.signal, (failure) => {
      if (!lifetime.signal.aborted) setState({ kind: 'failed', data, error: failure });
    }, undefined, (progress) => {
      if (!lifetime.signal.aborted) setState((current) => current?.kind === 'loading' && current.data === data
        ? { kind: 'loading', data, progress } : current);
    });
    void session.document.then(
      (document) => { if (!lifetime.signal.aborted) setState({ kind: 'loaded', data, document }); },
      (error: unknown) => { if (!lifetime.signal.aborted) setState({ kind: 'failed', data, error }); },
    );
    return () => { lifetime.abort(); void session.dispose(); };
  }, [attempt, data]);

  useEffect(() => () => { clearTimeout(settleTimer.current); }, []);

  const handleRenderZoom = useCallback((zoom: number): void => {
    clearTimeout(settleTimer.current);
    settleTimer.current = setTimeout(() => { setRenderZoom(zoom); }, 160);
  }, []);

  const handleVisible = useCallback((page: number): void => { setCurrentPage(page); }, []);
  const handleRendered = useCallback((page: number): void => {
    setRendered((current) => {
      if (current.has(page)) return current;
      const next = new Set(current);
      next.add(page);
      return next;
    });
  }, []);
  const handleSize = useCallback((size: { readonly width: number }): void => {
    setPageWidth((current) => current ?? size.width);
  }, []);

  if (data === undefined) {
    return <UnviewableBody path={path} reason={t("PDF 预览需要原始字节，而不是文本内容。")} title="PDF" />;
  }
  if (state?.data !== data) {
    return <LoadingIndicator label={t("正在准备 PDF…")} />;
  }
  if (state.kind === 'failed') {
    const message = state.error instanceof PdfWorkerFailure
      ? 'PDF 渲染进程未能启动，预览不可用。'
      : state.error instanceof Error ? state.error.message : String(state.error);
    return <div role="alert" className="grid min-h-0 flex-1 place-items-center p-6">
      <div className="flex max-w-md flex-col items-center gap-2 text-center text-[12.5px] text-fg-2">
        <p className="m-0 font-medium text-fg">{t(`无法打开 PDF`)}</p>
        <p className="m-0 break-words text-danger">{message}</p>
        <button type="button" onClick={() => { setState({ kind: 'loading', data }); setAttempt((value) => value + 1); }}
          className="mt-1 inline-flex items-center gap-1 rounded-md border border-line px-2.5 py-1 text-[12px] hover:bg-hover">
          <RotateCcw size={12} />{t("重试")}
        </button>
      </div>
    </div>;
  }
  if (state.kind === 'loading') {
    const total = state.progress?.total ?? 0;
    const loaded = state.progress?.loaded ?? 0;
    return <div className="flex min-h-0 flex-1 flex-col">
      {total > 0 && <ProgressBar value={loaded / total} label={t(`载入 PDF ${Math.min(100, Math.round(loaded / total * 100))}%`)} />}
      <LoadingIndicator label={t("正在打开 PDF…")} detail={total > 0 ? `${(loaded / 1_048_576).toFixed(1)} / ${(total / 1_048_576).toFixed(1)} MB` : undefined} />
    </div>;
  }

  const numPages = Math.min(state.document.numPages, MAX_PDF_PAGES);
  const clipped = state.document.numPages > MAX_PDF_PAGES;
  const renderedCount = Math.min(rendered.size, numPages);
  const complete = renderedCount >= numPages;
  return <div ref={viewport} className="flex min-h-0 flex-1 flex-col overflow-hidden" data-pdf-preview>
    <div className="flex shrink-0 items-center gap-1.5 border-b border-line px-2.5 py-1.5 text-[11.5px] text-fg-3">
      <span className="min-w-0 flex-1 truncate font-mono" title={path}>{path}</span>
      <span className="shrink-0 tabular-nums">{t(`${currentPage} / ${numPages} 页`)}</span>
      <CitationButton onClick={onCiteToChat === undefined ? undefined : () => {
        documentViewerStore.report(path, `page:${currentPage}`);
        onCiteToChat({ kind: 'pdf-page', path, page: currentPage });
      }}
        title={t(`引用第 ${currentPage} 页到对话`)} />
      {!complete && <button type="button" onClick={() => { setPaused((value) => !value); }}
        className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-1 text-[11px] text-fg-3 hover:bg-hover hover:text-fg">
        {paused ? <><Play size={11} />{t("继续渲染")}</> : <><CircleStop size={11} />{t("停止渲染")}</>}
      </button>}
    </div>
    <ProgressBar value={numPages === 0 ? 1 : renderedCount / numPages}
      label={t(`已渲染 ${renderedCount} / ${numPages} 页${complete ? ' · 已完成' : paused ? ' · 已暂停' : ''}`)} />
    {clipped && <p role="note" className="m-0 shrink-0 border-b border-line bg-warn-soft px-3 py-1 text-[11px] text-fg-2">{t(`
 这个 PDF 有 ${state.document.numPages.toLocaleString()} 页，预览只展开前 ${MAX_PDF_PAGES.toLocaleString()} 页；其余页面可用外部阅读器打开。
 `)}</p>}
    <ZoomViewport preference={preference} intrinsicWidth={pageWidth} horizontalInset={24} labels={ZOOM_LABELS}
      onPreference={setPreference} onRenderZoom={handleRenderZoom}>
      <div className={cn('flex flex-col gap-3 p-3', paused && 'opacity-90')}>
        {Array.from({ length: numPages }, (_, index) => <PdfPage key={index} document={state.document} page={index + 1}
          eager={index === 0 || index === currentPage - 1} zoom={renderZoom} signal={pageLifetime.signal}
          paused={paused} attempt={attempt} onVisible={handleVisible} onRendered={handleRendered}
          onSize={index === 0 ? handleSize : undefined} />)}
      </div>
    </ZoomViewport>
  </div>;
}