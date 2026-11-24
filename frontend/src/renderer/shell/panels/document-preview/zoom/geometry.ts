/**
 * 缩放的纯数学：fit-width、倍率夹取、步进与指针锚定。
 *
 * 指针锚定公式：指针下的文档坐标 = (scroll + pointer) / zoom。缩放后把同一
 * 文档坐标放回指针下，即 `nextScroll = documentPoint * nextZoom - pointer`。
 * 这样 Ctrl+滚轮时页面不会“跳走”，而不是只从中心缩放。
 */
import { MAX_ZOOM, MIN_ZOOM, ZOOM_STEPS } from './types';

/**
 * 计算适配宽度的倍率。
 * @param viewportWidth - 滚动视口宽度（px）。
 * @param intrinsicWidth - 内容原始宽度（px）；未测出时返回 1。
 * @param horizontalInset - 视口左右要预留的像素。
 * @returns 不超过 1 的倍率；窄内容保持 100%，不放大。
 */
export function fitWidthZoom(viewportWidth: number, intrinsicWidth: number | undefined, horizontalInset = 0): number {
  if (intrinsicWidth === undefined || intrinsicWidth <= 0 || viewportWidth <= 0) return 1;
  const available = Math.max(0, viewportWidth - horizontalInset);
  return Math.min(1, Math.max(MIN_ZOOM, available / intrinsicWidth));
}

/**
 * 把倍率夹到允许范围。
 * @param scale - 任意倍率。
 * @returns [MIN_ZOOM, MAX_ZOOM] 内的值。
 */
export function clampZoom(scale: number): number {
  if (!Number.isFinite(scale)) return 1;
  return Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, scale));
}

/**
 * 工具栏按钮的目标倍率：在当前倍率上找下一个/上一个档位。
 * @param current - 当前倍率。
 * @param direction - 1 放大，-1 缩小。
 * @returns 下一个档位；已在端点时返回夹取后的当前值。
 */
export function stepZoom(current: number, direction: 1 | -1): number {
  const value = clampZoom(current);
  if (direction > 0) return ZOOM_STEPS.find((step) => step > value + 1e-6) ?? MAX_ZOOM;
  return [...ZOOM_STEPS].reverse().find((step) => step < value - 1e-6) ?? MIN_ZOOM;
}

/** 滚动位置与指针位置。 */
export interface ZoomAnchor {
  readonly scrollLeft: number;
  readonly scrollTop: number;
  /** 指针相对滚动视口左上角的坐标。 */
  readonly pointerX: number;
  readonly pointerY: number;
  readonly previousZoom: number;
  readonly nextZoom: number;
}

/**
 * 计算指针锚定缩放后的滚动位置。
 * @param anchor - 缩放前的滚动、指针与倍率。
 * @returns 新的 scrollLeft / scrollTop；调用方负责夹取到合法范围。
 */
export function zoomAboutPointer(anchor: ZoomAnchor): { readonly scrollLeft: number; readonly scrollTop: number } {
  const ratio = anchor.nextZoom / anchor.previousZoom;
  if (!Number.isFinite(ratio) || ratio <= 0) {
    return { scrollLeft: anchor.scrollLeft, scrollTop: anchor.scrollTop };
  }
  return {
    scrollLeft: (anchor.scrollLeft + anchor.pointerX) * ratio - anchor.pointerX,
    scrollTop: (anchor.scrollTop + anchor.pointerY) * ratio - anchor.pointerY,
  };
}

/**
 * 当前倍率在档位中的百分比文字。
 * @param scale - 倍率。
 * @returns 四舍五入的整数百分比。
 */
export function zoomPercent(scale: number): number {
  return Math.round(clampZoom(scale) * 100);
}