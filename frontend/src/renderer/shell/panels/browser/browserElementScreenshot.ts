/**
 * Element screenshot capture.
 *
 * ZCode captures the main-process guest once and crops the selected element's
 * CSS rect from it (two-frame wait so animations settle).  The same routine is
 * used by the element picker and by Design mode's selected element attachment.
 */

export interface ElementCaptureRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface ElementCropBox {
  x: number;
  y: number;
  width: number;
  height: number;
}

/**
 * Map a CSS-pixel element rect into image pixels.  The capture width is the
 * authoritative scale factor (device-scale factor / zoom are already baked
 * into it) and a small margin keeps visual context around the element.
 */
export function elementCropBox(
  rect: ElementCaptureRect,
  viewportWidth: number,
  imageWidth: number,
  imageHeight?: number,
  margin = 8,
): ElementCropBox {
  const safeViewport = Math.max(1, Number(viewportWidth) || 1);
  const scale = Math.max(0.01, Math.min(8, (Number(imageWidth) || safeViewport) / safeViewport));
  const marginPx = Math.max(0, Number(margin) || 0);
  const left = Math.max(0, (Number(rect.x) || 0) - marginPx) * scale;
  const top = Math.max(0, (Number(rect.y) || 0) - marginPx) * scale;
  const maxWidth = Number(imageWidth) || left + 1;
  const maxHeight = Number(imageHeight) || Number.POSITIVE_INFINITY;
  const width = Math.max(1, Math.min(maxWidth - left, ((Number(rect.width) || 1) + marginPx * 2) * scale));
  const height = Math.max(1, Math.min(maxHeight - top, ((Number(rect.height) || 1) + marginPx * 2) * scale));
  return {
    x: Math.round(left),
    y: Math.round(top),
    width: Math.max(1, Math.round(width)),
    height: Math.max(1, Math.round(height)),
  };
}

export interface ElementScreenshotOptions {
  /** Wait two animation frames before capture by default (matches ZCode). */
  waitForFrames?: boolean;
  margin?: number;
  maxWidth?: number;
}

/** Wait for two animation frames so pending layout/animation settles. */
export function waitTwoFrames(): Promise<void> {
  if (typeof requestAnimationFrame !== 'function') return Promise.resolve();
  return new Promise((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  });
}

/**
 * Crop a `capturePage()` data URL to the element rect.  Returns the original
 * capture when canvas decoding fails (a screenshot with context is better than
 * no attachment), so callers never surface a broken image.
 */
export async function cropElementDataUrl(
  dataUrl: string,
  rect: ElementCaptureRect,
  viewportWidth: number,
  options: ElementScreenshotOptions = {},
): Promise<string> {
  if (typeof document === 'undefined' || typeof Image === 'undefined') return dataUrl;
  if (options.waitForFrames !== false) await waitTwoFrames();
  const image = new Image();
  image.src = dataUrl;
  try { await image.decode(); } catch { return dataUrl; }
  const box = elementCropBox(rect, viewportWidth, image.naturalWidth, image.naturalHeight, options.margin ?? 8);
  const canvas = document.createElement('canvas');
  canvas.width = box.width;
  canvas.height = box.height;
  const context = canvas.getContext('2d');
  if (!context) return dataUrl;
  context.drawImage(image, box.x, box.y, box.width, box.height, 0, 0, box.width, box.height);
  const maxWidth = options.maxWidth ?? 0;
  if (maxWidth > 0 && canvas.width > maxWidth) {
    const resized = document.createElement('canvas');
    resized.width = maxWidth;
    resized.height = Math.max(1, Math.round((canvas.height * maxWidth) / canvas.width));
    resized.getContext('2d')?.drawImage(canvas, 0, 0, resized.width, resized.height);
    return resized.toDataURL('image/png');
  }
  return canvas.toDataURL('image/png');
}

/** Stable, filename-safe attachment name for an element screenshot. */
export function elementScreenshotName(tag: string, selector: string, stamp = Date.now()): string {
  const stem = `${tag || 'element'}-${selector || ''}`
    .replace(/[^A-Za-z0-9._-]+/g, '-')
    .replace(/-{2,}/g, '-')
    .replace(/^[-._]+|[-._]+$/g, '')
    .slice(0, 60) || 'element';
  return `element-${stem}-${stamp}.png`;
}
