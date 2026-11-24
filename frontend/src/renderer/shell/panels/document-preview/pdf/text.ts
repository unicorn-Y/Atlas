/**
 * PDF 文本层：用 pdfjs 的文本项手工铺一层透明可选文本。
 *
 * 不依赖 pdf_viewer 的 TextLayerBuilder，避免把整个 viewer 样式/资源拉进包；
 * 文本坐标来自 viewport.transform 与每个文本项的 transform，和 canvas 完全对齐。
 * 选中文本后工具栏的“引用”会带上选区。
 */
import { Util, type PDFPageProxy, type PageViewport } from 'pdfjs-dist';
import type { RenderPdfText } from './render';

/** 文本层最多保留的文本项，防御超长页面。 */
const MAX_TEXT_ITEMS = 20_000;

/** pdfjs 文本项里本模块使用的字段（根导出没有 TextItem 类型）。 */
interface PdfTextItem {
  readonly str: string;
  readonly transform: readonly number[];
  readonly width: number;
  readonly height: number;
}

function isTextItem(item: unknown): item is PdfTextItem {
  return typeof item === 'object' && item !== null && 'str' in item && typeof (item as { str?: unknown }).str === 'string';
}

/**
 * 在宿主元素中创建绝对定位文本层。
 * @param host - 与 canvas 同尺寸的绝对定位容器。
 * @returns 与页面共享取消的文本渲染器。
 */
export function pdfTextRenderer(host: HTMLDivElement): RenderPdfText {
  return (page: PDFPageProxy, viewport: PageViewport) => {
    let cancelled = false;
    const layer = document.createElement('div');
    layer.className = 'pdf-text-layer';
    Object.assign(layer.style, {
      position: 'absolute', inset: '0', overflow: 'clip', lineHeight: '1',
      textAlign: 'initial', transformOrigin: '0 0', zIndex: '1',
    } satisfies Partial<CSSStyleDeclaration>);
    const promise = page.getTextContent().then((content) => {
      if (cancelled) return;
      const items = (content.items as unknown[]).filter(isTextItem).slice(0, MAX_TEXT_ITEMS);
      const fragment = document.createDocumentFragment();
      for (const item of items) {
        if (!item.str) continue;
        const transform = Util.transform(viewport.transform, item.transform as number[]);
        const fontHeight = Math.hypot(transform[2], transform[3]);
        if (!Number.isFinite(fontHeight) || fontHeight <= 0) continue;
        const span = document.createElement('span');
        span.textContent = item.str;
        Object.assign(span.style, {
          position: 'absolute',
          left: `${transform[4]}px`,
          top: `${transform[5] - fontHeight}px`,
          fontSize: `${fontHeight}px`,
          fontFamily: 'sans-serif',
          color: 'transparent',
          whiteSpace: 'pre',
          transformOrigin: '0 0',
          userSelect: 'text',
          cursor: 'text',
        } satisfies Partial<CSSStyleDeclaration>);
        fragment.append(span);
      }
      layer.append(fragment);
      if (!cancelled) host.append(layer);
    }).catch(() => {
      // 文本层失败不影响页面图像；不要把它升级成整页失败。
    });
    return {
      promise: promise.then(() => undefined),
      cancel() {
        cancelled = true;
        layer.remove();
      },
    };
  };
}