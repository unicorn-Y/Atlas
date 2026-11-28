/**
 * 单页显示：进入视口附近才渲染，缩放稳定后按新倍率重栅格化。
 *
 * 页面占位保持 3:4 比例，滚动条不会因为“还没渲染”而跳动；渲染先写离屏
 * canvas，再一次性拷贝到可见 canvas，避免重渲染时整页闪白。
 */
import { t } from '../../../../services/i18n';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { cn } from '../../../../ui/cn';
import { renderPdfPage, type PdfPageSize } from './render';
import type { PdfDocument } from './runtime';
import { pdfTextRenderer } from './text';

export interface PdfPageProps {
  readonly document: PdfDocument;
  /** 1 起的页号。 */
  readonly page: number;
  /** 首屏或跳页目标，立即请求渲染。 */
  readonly eager: boolean;
  /** 当前显示倍率（缩放稳定后的值）。 */
  readonly zoom: number;
  readonly signal: AbortSignal;
  /** 暂停渲染（超大数据量保护）。 */
  readonly paused: boolean;
  /** 重试计数；变化时强制重渲染。 */
  readonly attempt: number;
  readonly onVisible: (page: number) => void;
  readonly onRendered: (page: number) => void;
  readonly onSize?: (size: PdfPageSize) => void;
}

/**
 * 懒渲染的单页 PDF 画布。
 * @param props - 文档、页号、缩放与渲染生命周期。
 * @returns 占位或已渲染页面（含可选中文本层）。
 */
export function PdfPage({ document, page, eager, zoom, signal, paused, attempt, onVisible, onRendered, onSize }: PdfPageProps): ReactNode {
  const host = useRef<HTMLDivElement | null>(null);
  const canvas = useRef<HTMLCanvasElement | null>(null);
  const text = useRef<HTMLDivElement | null>(null);
  const renderedZoom = useRef<number | undefined>(undefined);
  const handledRetry = useRef(0);
  const pending = useRef<Promise<void>>(Promise.resolve());
  const textTask = useRef<ReturnType<ReturnType<typeof pdfTextRenderer>> | undefined>(undefined);
  const [requested, setRequested] = useState(eager);
  const [visible, setVisible] = useState(eager);
  const [state, setState] = useState<'idle' | 'rendering' | 'ready' | 'failed'>('idle');
  const [failure, setFailure] = useState('');
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    if (paused) return;
    const node = state === 'ready' ? canvas.current ?? host.current : host.current;
    if (node === null) return;
    if (typeof IntersectionObserver === 'undefined') {
      setRequested(true);
      setVisible(true);
      return;
    }
    let disposed = false;
    const observer = new IntersectionObserver((entries) => {
      if (disposed) return;
      const intersects = entries.some((entry) => entry.isIntersecting);
      setVisible(intersects);
      if (!intersects) return;
      setRequested(true);
      onVisible(page);
    }, { rootMargin: '120% 0px' });
    observer.observe(node);
    return () => { disposed = true; observer.disconnect(); };
  }, [page, onVisible, paused, state]);

  useEffect(() => () => { textTask.current?.cancel(); }, []);

  useEffect(() => {
    if (!requested || paused) return;
    const node = canvas.current;
    if (node === null) return;
    if (renderedZoom.current !== undefined && !visible) return;
    if (renderedZoom.current === zoom && handledRetry.current === retry) return;
    handledRetry.current = retry;
    const lifetime = new AbortController();
    const renderSignal = AbortSignal.any([lifetime.signal, signal]);
    let cancelled = false;
    const targetZoom = zoom;
    setState((current) => current === 'ready' ? current : 'rendering');
    setFailure('');
    pending.current = pending.current.then(async () => {
      renderSignal.throwIfAborted();
      const buffer = node.ownerDocument.createElement('canvas');
      try {
        const size = await renderPdfPage(document, page, buffer, renderSignal, window.devicePixelRatio * targetZoom,
          textTask.current === undefined ? (pdfPage, viewport) => {
            const renderer = pdfTextRenderer(text.current as HTMLDivElement);
            const task = renderer(pdfPage, viewport);
            textTask.current = task;
            return task;
          } : undefined);
        renderSignal.throwIfAborted();
        const context = node.getContext('2d');
        if (context === null) throw new Error(t("PDF 画布没有 2D 上下文"));
        node.width = buffer.width;
        node.height = buffer.height;
        node.style.setProperty('--pdf-page-width', `${size.width}px`);
        node.style.setProperty('--pdf-page-height', `${size.height}px`);
        context.drawImage(buffer, 0, 0);
        if (text.current !== null) {
          text.current.style.transform = targetZoom === 1 ? '' : `scale(${targetZoom})`;
          text.current.style.transformOrigin = '0 0';
        }
        renderedZoom.current = targetZoom;
        setState('ready');
        onSize?.(size);
        onRendered(page);
      } catch (error) {
        if (!cancelled && !renderSignal.aborted) {
          setFailure(error instanceof Error ? error.message : String(error));
          setState('failed');
        }
      } finally {
        buffer.width = 0;
        buffer.height = 0;
      }
    }).catch(() => undefined);
    return () => {
      cancelled = true;
      lifetime.abort();
    };
  }, [attempt, document, onRendered, onSize, page, paused, requested, retry, signal, visible, zoom]);

  return <div ref={host} className="relative mx-auto w-full" data-pdf-page={page}>
    {state !== 'ready' && failure.length === 0 && <div className={cn('grid w-full place-items-center bg-sunken text-[11px] text-fg-3', state === 'rendering' && 'animate-pulse')}
      style={{ aspectRatio: '3 / 4' }} role="status" aria-label={t(`正在渲染第 ${page} 页`)}>
      {state === 'rendering' ? t(`第 ${page} 页渲染中…`) : t(`第 ${page} 页`)}
    </div>}
    {failure.length > 0 && <div role="alert" className="flex w-full flex-col items-center gap-2 bg-danger-soft p-4 text-[11.5px] text-danger" style={{ aspectRatio: '3 / 4' }}>
      <span>{t(`第 ${page} 页渲染失败：${failure}`)}</span>
      <button type="button" className="rounded-md border border-line px-2 py-1 text-[11px] hover:bg-hover"
        onClick={() => { setState('rendering'); setRetry((value) => value + 1); }}>{t("重试这一页")}</button>
    </div>}
    <div className="relative mx-auto shadow-md" hidden={state !== 'ready'} style={{ width: '100%' }}>
      <canvas ref={canvas} className="block h-auto w-full" role="img" aria-label={t(`PDF 第 ${page} 页`)} />
      <div ref={text} className="absolute inset-0 overflow-clip" data-pdf-text />
    </div>
  </div>;
}