/**
 * Free-size responsive browser viewport.
 *
 * ZCode's responsive mode offers fixed device presets plus drag handles that
 * resize the page to any width/height (8 directions), with undo.  These pure
 * helpers own clamping, fit-scaling and edge maths so the panel and tests use
 * the same rules.  The panel applies the result through `browserCdp.setViewport`
 * for the main-process host and through CSS transform scaling for `<webview>`.
 */

export interface BrowserViewportSize {
  width: number;
  height: number;
}

export const BROWSER_VIEWPORT_MIN_WIDTH = 320;
export const BROWSER_VIEWPORT_MIN_HEIGHT = 240;
export const BROWSER_VIEWPORT_MAX_WIDTH = 4096;
export const BROWSER_VIEWPORT_MAX_HEIGHT = 4096;
export const BROWSER_VIEWPORT_DEFAULT_WIDTH = 1280;
export const BROWSER_VIEWPORT_DEFAULT_HEIGHT = 800;

export type BrowserViewportEdge = 'n' | 's' | 'e' | 'w' | 'ne' | 'nw' | 'se' | 'sw';

/** Clamp one dimension pair into the supported free-size range. */
export function normalizeFreeViewportSize(value: unknown): BrowserViewportSize | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  const width = typeof raw.width === 'number' && Number.isFinite(raw.width) ? Math.round(raw.width) : 0;
  const height = typeof raw.height === 'number' && Number.isFinite(raw.height) ? Math.round(raw.height) : 0;
  if (width <= 0 || height <= 0) return null;
  return clampViewportSize({ width, height });
}

export function clampViewportSize(size: BrowserViewportSize): BrowserViewportSize {
  return {
    width: Math.max(BROWSER_VIEWPORT_MIN_WIDTH, Math.min(BROWSER_VIEWPORT_MAX_WIDTH, Math.round(size.width))),
    height: Math.max(BROWSER_VIEWPORT_MIN_HEIGHT, Math.min(BROWSER_VIEWPORT_MAX_HEIGHT, Math.round(size.height))),
  };
}

/** Scale used to fit a simulated viewport into the visible stage (never > 1). */
export function fitViewportScale(
  stage: BrowserViewportSize,
  viewport: BrowserViewportSize,
): number {
  if (stage.width <= 0 || stage.height <= 0 || viewport.width <= 0 || viewport.height <= 0) return 1;
  return Math.max(0.1, Math.min(1, stage.width / viewport.width, stage.height / viewport.height));
}

/**
 * Resize one viewport from a drag gesture.  West/north edges grow the size in
 * the opposite direction so dragging left/up makes the viewport larger, which
 * matches the visual handle position.
 */
export function resizeViewportByEdge(
  start: BrowserViewportSize,
  deltaX: number,
  deltaY: number,
  edge: BrowserViewportEdge,
): BrowserViewportSize {
  let width = start.width;
  let height = start.height;
  if (edge.includes('e')) width = start.width + deltaX;
  if (edge.includes('w')) width = start.width - deltaX;
  if (edge.includes('s')) height = start.height + deltaY;
  if (edge.includes('n')) height = start.height - deltaY;
  return clampViewportSize({ width, height });
}

export interface BrowserViewportPreset {
  id: string;
  label: string;
  width: number;
  height: number;
}

export const BROWSER_VIEWPORT_PRESETS: BrowserViewportPreset[] = [
  { id: 'phone', label: '手机', width: 390, height: 844 },
  { id: 'tablet', label: '平板', width: 820, height: 1180 },
  { id: 'laptop', label: '笔记本', width: 1280, height: 800 },
  { id: 'desktop', label: '桌面', width: 1440, height: 900 },
];

export interface BrowserViewportHistory {
  push(size: BrowserViewportSize): BrowserViewportSize;
  undo(): BrowserViewportSize | null;
  current(): BrowserViewportSize | null;
}

/** Tiny bounded undo stack (ZCode's responsive toolbar offers one-step undo). */
export function createViewportHistory(limit = 10): BrowserViewportHistory {
  const stack: BrowserViewportSize[] = [];
  return {
    push(size) {
      const normalized = clampViewportSize(size);
      stack.push(normalized);
      if (stack.length > Math.max(1, limit)) stack.shift();
      return normalized;
    },
    undo() {
      stack.pop();
      return stack.length ? stack[stack.length - 1] : null;
    },
    current() {
      return stack.length ? stack[stack.length - 1] : null;
    },
  };
}
