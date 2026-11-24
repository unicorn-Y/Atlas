import { describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { PdfBody } from './PdfBody';
import { PdfWorkerFailure, isPdfWorkerFailure } from './errors';
import { renderPdfPage } from './render';
import { openPdf, pdfAssetUrl, pdfDocumentOptions, type PdfRuntime } from './runtime';

const documentStub = { numPages: 3, getPage: vi.fn() };

function runtimeOf(load: PdfRuntime['load']): PdfRuntime {
  return { load };
}

describe('openPdf', () => {
  it('opens bytes through the injected runtime and disposes idempotently', async () => {
    const destroy = vi.fn(async () => undefined);
    const load = vi.fn(() => ({ promise: Promise.resolve(documentStub), destroy }));
    const session = openPdf(new Uint8Array([1, 2, 3]), new AbortController().signal, undefined, runtimeOf(load));
    await expect(session.document).resolves.toBe(documentStub);
    expect(load).toHaveBeenCalledOnce();
    await session.dispose();
    await session.dispose();
    expect(destroy).toHaveBeenCalledTimes(1);
  });

  it('wraps worker startup failures and reports them once', async () => {
    const report = vi.fn();
    const runtime = runtimeOf(() => ({ promise: Promise.reject(new Error('Setting up fake worker failed')), destroy: vi.fn(async () => undefined) }));
    const session = openPdf(new Uint8Array([1]), new AbortController().signal, report, runtime);
    await expect(session.document).rejects.toBeInstanceOf(PdfWorkerFailure);
    expect(report).toHaveBeenCalledOnce();
    expect(report.mock.calls[0]?.[0]).toBeInstanceOf(PdfWorkerFailure);
    expect(isPdfWorkerFailure(new Error('worker crashed'))).toBe(true);
    expect(isPdfWorkerFailure(new Error('Invalid PDF structure'))).toBe(false);
  });

  it('rejects when the lifetime is already aborted', async () => {
    const controller = new AbortController();
    controller.abort();
    const session = openPdf(new Uint8Array([1]), controller.signal, undefined,
      runtimeOf(() => ({ promise: Promise.resolve(documentStub), destroy: vi.fn(async () => undefined) })));
    await expect(session.document).rejects.toMatchObject({ name: 'AbortError' });
  });
});

describe('pdfAssetUrl', () => {
  it('resolves bundled CMaps and standard fonts against the app base', () => {
    expect(pdfAssetUrl('cmaps', '/', 'http://127.0.0.1:5173/index.html'))
      .toBe('http://127.0.0.1:5173/pdfjs/cmaps/');
    expect(pdfAssetUrl('standard_fonts', './', 'file:///D:/Atlas/frontend/dist/index.html'))
      .toBe('file:///D:/Atlas/frontend/dist/pdfjs/standard_fonts/');
    expect(pdfAssetUrl('cmaps', './', 'http://127.0.0.1:8765/app/index.html'))
      .toBe('http://127.0.0.1:8765/app/pdfjs/cmaps/');
  });
});

describe('pdfDocumentOptions', () => {
  it('passes both static asset URLs with packed CMaps and main-thread fetches', () => {
    const data = new Uint8Array([1, 2, 3]);
    const options = pdfDocumentOptions(data, './', 'file:///app/dist/index.html');
    expect(options).toMatchObject({
      data,
      cMapPacked: true,
      useWorkerFetch: false,
      isEvalSupported: false,
      stopAtErrors: false,
      cMapUrl: 'file:///app/dist/pdfjs/cmaps/',
      standardFontDataUrl: 'file:///app/dist/pdfjs/standard_fonts/',
    });
  });
});

describe('renderPdfPage', () => {
  const viewport = { width: 600, height: 800 };
  function pageOf(render: () => Promise<void>, cancel = vi.fn()): { page: Record<string, unknown>; cleanup: ReturnType<typeof vi.fn> } {
    const cleanup = vi.fn();
    return {
      cleanup,
      page: {
        getViewport: () => viewport,
        render: () => ({ promise: render(), cancel }),
        cleanup,
      },
    };
  }

  function canvasOf(): { canvas: HTMLCanvasElement; properties: Map<string, string> } {
    const properties = new Map<string, string>();
    const context = { fake: true };
    const canvas = {
      width: 0, height: 0,
      style: { setProperty: (name: string, value: string) => { properties.set(name, value); } },
      getContext: () => context,
    } as unknown as HTMLCanvasElement;
    return { canvas, properties };
  }

  it('renders a page and caps raster allocation while keeping CSS size', async () => {
    const cancel = vi.fn();
    const { page, cleanup } = pageOf(async () => undefined, cancel);
    const document = { numPages: 1, getPage: async () => page } as never;
    const { canvas, properties } = canvasOf();
    const size = await renderPdfPage(document, 1, canvas, new AbortController().signal, 10);
    expect(size).toEqual(viewport);
    expect(cleanup).toHaveBeenCalledOnce();
    expect(canvas.width).toBeGreaterThan(600);
    expect(canvas.width).toBeLessThan(6_000);
    expect(canvas.height).toBeGreaterThan(800);
    expect(properties.get('--pdf-page-width')).toBe('600px');
    expect(properties.get('--pdf-page-height')).toBe('800px');
  });

  it('attaches the optional text layer with the same page and viewport', async () => {
    const { page } = pageOf(async () => undefined);
    const document = { numPages: 1, getPage: async () => page } as never;
    const { canvas } = canvasOf();
    const renderText = vi.fn((_page: unknown, _viewport: unknown) => ({ promise: Promise.resolve(), cancel: vi.fn() }));
    await renderPdfPage(document, 1, canvas, new AbortController().signal, 1, renderText);
    expect(renderText).toHaveBeenCalledOnce();
    expect(renderText.mock.calls[0]?.[0]).toBe(page);
  });

  it('cancels and cleans up when rasterization fails', async () => {
    const cancel = vi.fn();
    const { page, cleanup } = pageOf(() => Promise.reject(new Error('render exploded')), cancel);
    const document = { numPages: 1, getPage: async () => page } as never;
    const { canvas } = canvasOf();
    await expect(renderPdfPage(document, 1, canvas, new AbortController().signal, 1)).rejects.toThrow('render exploded');
    expect(cancel).toHaveBeenCalledOnce();
    expect(cleanup).toHaveBeenCalledOnce();
  });

  it('refuses to render with an aborted signal', async () => {
    const getPage = vi.fn();
    const document = { numPages: 1, getPage } as never;
    const controller = new AbortController();
    controller.abort();
    await expect(renderPdfPage(document, 1, canvasOf().canvas, controller.signal, 1)).rejects.toMatchObject({ name: 'AbortError' });
    expect(getPage).not.toHaveBeenCalled();
  });
});

describe('PdfBody', () => {
  it('explains that text content is not a PDF instead of showing an empty viewer', () => {
    const html = renderToStaticMarkup(<PdfBody path="report.pdf" definition={{
      id: 'document-preview/pdf', extensions: ['pdf'], title: () => 'PDF', loading: 'bytes',
    }} content={{ kind: 'text', text: 'not a pdf' }} />);
    expect(html).toContain('data-document-unviewable');
    expect(html).toContain('PDF 预览需要原始字节');
    expect(html).not.toContain('data-pdf-preview');
  });
});