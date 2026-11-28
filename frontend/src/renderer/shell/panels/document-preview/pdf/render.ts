/**
 * 单页 PDF 栅格化：取消、像素上限与页面清理。
 *
 * 渲染总是先写进调用方提供的 canvas；取消后不再触碰任何 DOM 尺寸，
 * `page.cleanup()` 放在 finally，确保异常路径也不泄漏页面资源。
 */
import { t } from '../../../../services/i18n';
import type { PDFPageProxy, PageViewport } from 'pdfjs-dist';
import type { PdfDocument } from './runtime';

/** CSS 像素下的页面尺寸。 */
export interface PdfPageSize {
  readonly width: number;
  readonly height: number;
}

/** 可选的文本层渲染；与 canvas 共享同一取消屏障。 */
export type RenderPdfText = (page: PDFPageProxy, viewport: PageViewport) => {
  readonly promise: Promise<void>;
  cancel(): void;
};

/** 单页最大位图面积（16M 像素）；超过时限制实际栅格倍率，但不改显示尺寸。 */
const MAX_RASTER_PIXELS = 16_777_216;

/**
 * 把一页渲染进独占的 canvas。
 * @param document - 已打开的 PDF 文档。
 * @param pageNumber - 1 起的页号。
 * @param canvas - 本次渲染独占的 canvas。
 * @param signal - 渲染生命周期。
 * @param pixelRatio - 设备像素比 × 当前缩放。
 * @param renderText - 可选文本层，与页面共享清理。
 * @returns 页面完成渲染后的 CSS 尺寸。
 */
export async function renderPdfPage(
  document: PdfDocument,
  pageNumber: number,
  canvas: HTMLCanvasElement,
  signal: AbortSignal,
  pixelRatio: number,
  renderText?: RenderPdfText,
): Promise<PdfPageSize> {
  signal.throwIfAborted();
  const page: PDFPageProxy = await document.getPage(pageNumber);
  try {
    signal.throwIfAborted();
    const viewport = page.getViewport({ scale: 96 / 72 });
    const ratio = Math.min(pixelRatio, Math.sqrt(MAX_RASTER_PIXELS / (viewport.width * viewport.height)));
    canvas.width = Math.max(1, Math.floor(viewport.width * ratio));
    canvas.height = Math.max(1, Math.floor(viewport.height * ratio));
    canvas.style.setProperty('--pdf-page-width', `${viewport.width}px`);
    canvas.style.setProperty('--pdf-page-height', `${viewport.height}px`);
    const context = canvas.getContext('2d');
    if (context === null) throw new Error(t("PDF 画布没有 2D 上下文"));
    const task = page.render({
      canvasContext: context,
      viewport,
      transform: ratio === 1 ? undefined : [ratio, 0, 0, ratio, 0, 0],
    });
    let text: ReturnType<RenderPdfText> | undefined;
    let cancelled = false;
    const cancel = (): void => {
      if (cancelled) return;
      cancelled = true;
      task.cancel();
      text?.cancel();
    };
    signal.addEventListener('abort', cancel, { once: true });
    try {
      text = renderText?.(page, viewport);
      if (signal.aborted) cancel();
      await Promise.all([task.promise, text?.promise]);
      signal.throwIfAborted();
      return { width: viewport.width, height: viewport.height };
    } catch (error) {
      cancel();
      await Promise.allSettled([task.promise, text?.promise]);
      throw error;
    } finally {
      signal.removeEventListener('abort', cancel);
    }
  } finally {
    page.cleanup();
  }
}