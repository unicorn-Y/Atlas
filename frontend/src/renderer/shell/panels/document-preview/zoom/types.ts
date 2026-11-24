/** 共享的缩放偏好与文案。 */

/** 自动适配宽度，或用户选定的固定倍率。 */
export type ZoomPreference =
  | { readonly kind: 'fit-width' }
  | { readonly kind: 'fixed'; readonly scale: number };

/** 新打开的预览默认宽度适配。 */
export const FIT_WIDTH: ZoomPreference = { kind: 'fit-width' };

/** 缩放倍率下限；低于此值没有阅读价值。 */
export const MIN_ZOOM = 0.25;
/** 缩放倍率上限；再高只会让像素变糊。 */
export const MAX_ZOOM = 4;
/** 工具栏按钮使用的档位（不含 fit-width）。 */
export const ZOOM_STEPS: readonly number[] = [0.5, 0.75, 1, 1.25, 1.5, 2, 2.5, 3, 4];

/** 缩放控件文案；由 Body 提供，组件不内置语言。 */
export interface ZoomLabels {
  readonly controls: string;
  readonly out: string;
  readonly into: string;
  readonly fitWidth: string;
  readonly value: (percent: number) => string;
  readonly reset: string;
}