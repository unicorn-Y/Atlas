/**
 * PDF 文档的打开与销毁。
 *
 * Worker 用 Vite 的 `?url` 资源引入，构建后是同版本独立文件；加载失败时
 * 包装成 {@link PdfWorkerFailure} 交给 Body 显示，而不是静默退回主线程
 * 解析（那会把大 PDF 直接卡死渲染进程）。
 */
import { getDocument, GlobalWorkerOptions, type PDFDocumentProxy } from 'pdfjs-dist';
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url';
import { PdfWorkerFailure, isPdfWorkerFailure } from './errors';

/** Body 需要的文档能力；测试可注入最小实现。 */
export type PdfDocument = Pick<PDFDocumentProxy, 'numPages' | 'getPage'> & {
  /** 可选销毁，用于真实 pdfjs 文档。 */
  readonly destroy?: () => Promise<void>;
};

/** 一次 PDF 打开会话；dispose 可重复调用。 */
export interface PdfSession {
  readonly document: Promise<PdfDocument>;
  /** 取消加载/渲染并释放 Worker。 */
  dispose(): Promise<void>;
}

/** 加载进度；total 可能为 0（服务端没给 Content-Length）。 */
export interface PdfLoadProgress {
  readonly loaded: number;
  readonly total: number;
}

/** 可注入的 pdfjs 运行时，便于单测不启动真实 Worker。 */
export interface PdfRuntime {
  readonly load: (data: Uint8Array, onProgress?: (progress: PdfLoadProgress) => void) => { readonly promise: Promise<PdfDocument>; destroy(): Promise<void> };
}

let workerConfigured = false;

/** Directory (under the app base) the build copies pdfjs' CMaps and fonts to. */
const PDFJS_ASSET_ROOT = 'pdfjs';

/** Document-base used to make asset URLs absolute, including in tests. */
const documentHref = (): string => (typeof window !== 'undefined' && window.location ? window.location.href : 'http://localhost/');

/**
 * Absolute URL of one pdfjs static asset directory.
 *
 * pdf.js resolves relative CMaps/font paths against the document (or the
 * worker script in worker-fetch mode), so an absolute URL built from
 * `BASE_URL` is the one form that works in Vite dev, in the built app, and in
 * a `file://` Electron window alike.
 */
export function pdfAssetUrl(kind: 'cmaps' | 'standard_fonts', baseUrl: string = import.meta.env.BASE_URL, href: string = documentHref()): string {
  const relative = `${baseUrl}${PDFJS_ASSET_ROOT}/${kind}/`;
  try {
    return new URL(relative, href).href;
  } catch {
    return relative;
  }
}

/** Options handed to `getDocument`; exported so a test can assert what is passed. */
export interface PdfDocumentOptions {
  readonly data: Uint8Array;
  readonly isEvalSupported: false;
  readonly useWorkerFetch: false;
  readonly cMapPacked: true;
  readonly cMapUrl: string;
  readonly standardFontDataUrl: string;
  readonly stopAtErrors: false;
}

/**
 * Build the pdf.js document options for one file.
 *
 * `useWorkerFetch: false` keeps CMap/font reads on the main thread, so the
 * injected absolute URLs are honoured even where the worker's own base URL
 * differs (for example `dist/assets/pdf.worker.mjs`).
 */
export function pdfDocumentOptions(data: Uint8Array, baseUrl?: string, href?: string): PdfDocumentOptions {
  return {
    data,
    isEvalSupported: false,
    useWorkerFetch: false,
    cMapPacked: true,
    cMapUrl: pdfAssetUrl('cmaps', baseUrl, href),
    standardFontDataUrl: pdfAssetUrl('standard_fonts', baseUrl, href),
    stopAtErrors: false,
  };
}

/** 把构建产物里的 Worker 地址装进 pdfjs；重复调用幂等。 */
export function ensurePdfWorker(): void {
  if (workerConfigured) return;
  workerConfigured = true;
  GlobalWorkerOptions.workerSrc = workerUrl;
}

/** 默认运行时：真实 pdfjs。 */
export function createPdfRuntime(): PdfRuntime {
  ensurePdfWorker();
  return {
    load(data, onProgress) {
      const task = getDocument(pdfDocumentOptions(data));
      if (onProgress !== undefined) {
        task.onProgress = (progress: { loaded: number; total: number }) => onProgress({ loaded: progress.loaded, total: progress.total });
      }
      return { promise: task.promise as Promise<PdfDocument>, destroy: () => task.destroy() };
    },
  };
}

/**
 * 打开 PDF 字节。
 * @param data - 完整文件字节；调用方负责大小上限。
 * @param signal - 文档生命周期；中止时销毁加载任务。
 * @param reportFailure - Worker 启动失败回调（解决后仍可能触发）。
 * @param runtime - 可注入运行时。
 * @param onProgress - 字节加载进度。
 * @returns 文档 Promise 与幂等清理函数。
 */
export function openPdf(
  data: Uint8Array,
  signal: AbortSignal,
  reportFailure?: (error: PdfWorkerFailure) => void,
  runtime: PdfRuntime = createPdfRuntime(),
  onProgress?: (progress: PdfLoadProgress) => void,
): PdfSession {
  let disposed = false;
  let loading: ReturnType<PdfRuntime['load']> | undefined;
  let closing: Promise<void> | undefined;
  const dispose = (): Promise<void> => {
    if (closing !== undefined) return closing;
    disposed = true;
    closing = Promise.resolve().then(async () => {
      try { await loading?.destroy(); } catch (error) { console.error('[pdf] cleanup failed', error); }
    });
    return closing;
  };
  const aborted = (): void => { void dispose(); };
  signal.addEventListener('abort', aborted, { once: true });
  const document = Promise.resolve().then(() => {
    signal.throwIfAborted();
    loading = runtime.load(data.slice(), onProgress);
    return loading.promise;
  }).then(
    (document) => {
      if (disposed) { void document.destroy?.(); }
      return document as PdfDocument;
    },
    (error: unknown) => {
      const failure = isPdfWorkerFailure(error) ? new PdfWorkerFailure(error) : error;
      if (failure instanceof PdfWorkerFailure) {
        try { reportFailure?.(failure); } catch (reportError) { console.error('[pdf] failure callback threw', reportError); }
      }
      void dispose();
      throw failure;
    },
  );
  return { document, dispose };
}