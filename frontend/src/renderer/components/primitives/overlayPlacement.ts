/**
 * Deterministic overlay fitting: place a measured bubble beside an anchor,
 * flipping to the opposite side and then the perpendicular sides, and clamp
 * the result inside the viewport when nothing fits.
 *
 * This is the viewport half of the DSH `placeTooltip` contract, expressed
 * without React so tooltip, popover and hover-card all share one algorithm and
 * a unit test can assert the coordinates instead of reading layout.
 */

export type OverlaySide = 'top' | 'bottom' | 'left' | 'right';

export interface AnchorRect {
  left: number;
  right: number;
  top: number;
  bottom: number;
}

export interface OverlayPlacementInput {
  anchor: AnchorRect;
  /** Measured bubble border box. */
  width: number;
  height: number;
  viewportWidth: number;
  viewportHeight: number;
  /** Preferred side. */
  side: OverlaySide;
  /** Horizontal edge alignment for top/bottom bubbles. */
  align?: 'center' | 'end' | 'start';
  /** Gap between anchor and bubble for the primary axis. */
  gap?: number;
  /** Minimum distance to every viewport edge. */
  margin?: number;
}

export interface OverlayPlacement {
  left: number;
  top: number;
  width: number;
  height: number;
  side: OverlaySide;
  /** No complete side fitted; the bubble was clamped into the viewport. */
  overflow: boolean;
}

const OPPOSITE: Record<OverlaySide, OverlaySide> = {
  top: 'bottom', bottom: 'top', left: 'right', right: 'left',
};

const PERPENDICULAR: Record<OverlaySide, readonly [OverlaySide, OverlaySide]> = {
  top: ['right', 'left'],
  bottom: ['right', 'left'],
  left: ['bottom', 'top'],
  right: ['bottom', 'top'],
};

export const OVERLAY_MARGIN = 12;

/**
 * Fit a bubble.
 *
 * Horizontal sides use a 10px gap (DSH parity); top/bottom use `gap` (8 by
 * default). A bubble wider/taller than the viewport is shrunk before fitting
 * so the clamp can still keep all four edges inside.
 */
export function placeOverlay(input: OverlayPlacementInput): OverlayPlacement {
  const margin = input.margin ?? OVERLAY_MARGIN;
  const gap = input.gap ?? 8;
  const align = input.align ?? 'center';
  const viewportWidth = Math.max(0, input.viewportWidth);
  const viewportHeight = Math.max(0, input.viewportHeight);
  const maxWidth = Math.max(0, viewportWidth - margin * 2);
  const maxHeight = Math.max(0, viewportHeight - margin * 2);
  const width = Math.min(input.width, maxWidth);
  const height = Math.min(input.height, maxHeight);
  const anchor = input.anchor;
  const clampX = (x: number) => Math.max(margin, Math.min(x, viewportWidth - margin - width));
  const clampY = (y: number) => Math.max(margin, Math.min(y, viewportHeight - margin - height));
  const centeredX = () => {
    if (align === 'start') return anchor.left;
    if (align === 'end') return anchor.right - width;
    return (anchor.left + anchor.right - width) / 2;
  };
  const positions: Record<OverlaySide, { left: number; top: number }> = {
    right: { left: anchor.right + 10, top: clampY((anchor.top + anchor.bottom - height) / 2) },
    left: { left: anchor.left - 10 - width, top: clampY((anchor.top + anchor.bottom - height) / 2) },
    bottom: { left: clampX(centeredX()), top: anchor.bottom + gap },
    top: { left: clampX(centeredX()), top: anchor.top - gap - height },
  };
  const candidates: OverlaySide[] = [input.side, OPPOSITE[input.side], ...PERPENDICULAR[input.side]];
  for (const candidate of candidates) {
    const position = positions[candidate];
    if (position.left >= margin && position.top >= margin
      && position.left + width <= viewportWidth - margin
      && position.top + height <= viewportHeight - margin) {
      return { ...position, side: candidate, width, height, overflow: false };
    }
  }
  const fallback = positions[input.side];
  return {
    left: clampX(fallback.left),
    top: clampY(fallback.top),
    side: input.side,
    width,
    height,
    overflow: true,
  };
}

/** Clamp one axis value so a `length`-wide box stays inside `[0, extent]`. */
export function clampAxis(value: number, length: number, extent: number, margin = OVERLAY_MARGIN): number {
  return Math.max(margin, Math.min(value, extent - margin - length));
}

/**
 * Max height for a bottom-anchored overlay: from its measured bottom edge up to
 * the viewport top margin, never above the design cap. DSH's
 * `useAnchoredMaxHeight`, as a pure function.
 */
export function anchoredMaxHeight(bottom: number, cap: number, margin = OVERLAY_MARGIN): number {
  return Math.max(0, Math.min(cap, bottom - margin));
}