/**
 * 图片预览的纯几何：适应窗口、缩放步进、平移边界、以指针为锚点的缩放、
 * 旋转后的尺寸。全部不依赖 DOM，ImageBody 只把这些结果映射到样式。
 */

/** 二维尺寸。 */
export interface Size {
  readonly width: number;
  readonly height: number;
}

/** 二维点/偏移。 */
export interface Point {
  readonly x: number;
  readonly y: number;
}

/** 缩放与平移状态；`x`/`y` 是相对视口中心的偏移。 */
export interface ZoomState {
  readonly scale: number;
  readonly x: number;
  readonly y: number;
}

/** 图片显示的两种模式。 */
export type ZoomMode = 'fit' | 'actual';

/** 缩放下限。 */
export const MIN_SCALE = 0.1;

/** 缩放上限。 */
export const MAX_SCALE = 8;

/** 工具栏/滚轮使用的缩放档位。 */
export const ZOOM_STEPS: readonly number[] = [0.25, 0.33, 0.5, 0.67, 0.75, 1, 1.25, 1.5, 2, 3, 4, 6, 8];

/**
 * 把缩放钳制到合法区间。
 * @param scale - 原始缩放。
 * @returns [MIN_SCALE, MAX_SCALE] 内的有限数；非法输入退回 1。
 */
export function clampScale(scale: number): number {
  if (!Number.isFinite(scale) || scale <= 0) return 1;
  return Math.min(MAX_SCALE, Math.max(MIN_SCALE, scale));
}

/**
 * 适应窗口的缩放：完整放进视口，且不放大。
 * @param viewport - 视口尺寸。
 * @param intrinsic - 图片原始尺寸。
 * @param inset - 四周留白，单边像素。
 * @returns 计算出的缩放。
 */
export function fitScale(viewport: Size, intrinsic: Size, inset = 0): number {
  if (viewport.width <= 0 || viewport.height <= 0 || intrinsic.width <= 0 || intrinsic.height <= 0) return 1;
  const width = Math.max(1, viewport.width - inset * 2);
  const height = Math.max(1, viewport.height - inset * 2);
  return clampScale(Math.min(1, width / intrinsic.width, height / intrinsic.height));
}

/**
 * 上/下一档缩放。
 * @param scale - 当前缩放。
 * @param direction - 放大或缩小。
 * @returns 档位表里的下一个值；到端点时返回端点。
 */
export function nextZoom(scale: number, direction: 'in' | 'out'): number {
  const current = clampScale(scale);
  const epsilon = 1e-6;
  if (direction === 'in') {
    return ZOOM_STEPS.find((step) => step > current + epsilon) ?? MAX_SCALE;
  }
  for (let index = ZOOM_STEPS.length - 1; index >= 0; index -= 1) {
    const step = ZOOM_STEPS[index];
    if (step !== undefined && step < current - epsilon) return step;
  }
  return MIN_SCALE;
}

/**
 * 平移边界：内容超出视口时，中心两侧各能移动多少。
 * @param content - 当前显示尺寸（已含缩放）。
 * @param viewport - 视口尺寸。
 * @returns 各轴的绝对偏移上限；内容小于视口时为 0。
 */
export function panBounds(content: Size, viewport: Size): Point {
  return {
    x: Math.max(0, (content.width - viewport.width) / 2),
    y: Math.max(0, (content.height - viewport.height) / 2),
  };
}

/**
 * 把平移偏移钳制在边界内。
 * @param pan - 期望偏移。
 * @param bounds - {@link panBounds} 的结果。
 */
export function clampPan(pan: Point, bounds: Point): Point {
  return {
    x: Math.min(bounds.x, Math.max(-bounds.x, Number.isFinite(pan.x) ? pan.x : 0)),
    y: Math.min(bounds.y, Math.max(-bounds.y, Number.isFinite(pan.y) ? pan.y : 0)),
  };
}

/**
 * 以指针为锚点缩放：指针下的内容保持不动。
 * @param state - 缩放前的状态；x/y 相对视口中心。
 * @param point - 指针位置，同样相对视口中心。
 * @param nextScale - 目标缩放。
 * @returns 新的缩放与偏移。
 */
export function zoomAboutPoint(state: ZoomState, point: Point, nextScale: number): ZoomState {
  const from = clampScale(state.scale);
  const to = clampScale(nextScale);
  const ratio = to / from;
  return {
    scale: to,
    x: point.x - (point.x - state.x) * ratio,
    y: point.y - (point.y - state.y) * ratio,
  };
}

/**
 * 把任意角度归一化为 0/90/180/270。
 * @param degrees - 角度。
 */
export function normalizeRotation(degrees: number): 0 | 90 | 180 | 270 {
  if (!Number.isFinite(degrees)) return 0;
  const normalized = ((Math.round(degrees / 90) * 90) % 360 + 360) % 360;
  return normalized as 0 | 90 | 180 | 270;
}

/**
 * 旋转后的包围尺寸。
 * @param size - 原始尺寸。
 * @param degrees - 旋转角度（会被归一化）。
 */
export function rotatedSize(size: Size, degrees: number): Size {
  const rotation = normalizeRotation(degrees);
  return rotation === 90 || rotation === 270
    ? { width: size.height, height: size.width }
    : { width: size.width, height: size.height };
}

/**
 * 图片在屏幕上占用的尺寸。
 * @param intrinsic - 原始尺寸。
 * @param scale - 缩放。
 * @param rotation - 旋转角度。
 */
export function displaySize(intrinsic: Size, scale: number, rotation: number): Size {
  const rotated = rotatedSize(intrinsic, rotation);
  const actual = clampScale(scale);
  return { width: rotated.width * actual, height: rotated.height * actual };
}