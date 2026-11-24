import { describe, expect, it } from 'vitest';
import { anchoredMaxHeight, clampAxis, placeOverlay } from './overlayPlacement';

const anchor = { left: 300, right: 340, top: 300, bottom: 320 };

describe('placeOverlay', () => {
  it('keeps the preferred side when the bubble fits', () => {
    const placement = placeOverlay({
      anchor, width: 160, height: 80, viewportWidth: 800, viewportHeight: 600, side: 'right',
    });
    expect(placement).toMatchObject({ side: 'right', left: 350, overflow: false });
    expect(placement.top).toBe(270);
  });

  it('flips to the opposite side when the preferred side overflows', () => {
    const nearRightEdge = { left: 700, right: 740, top: 300, bottom: 320 };
    const placement = placeOverlay({
      anchor: nearRightEdge, width: 200, height: 80, viewportWidth: 800, viewportHeight: 600, side: 'right',
    });
    expect(placement.side).toBe('left');
    expect(placement.left).toBe(490);
    expect(placement.overflow).toBe(false);
  });

  it('falls back to a perpendicular side before clamping', () => {
    const center = { left: 380, right: 420, top: 290, bottom: 310 };
    const placement = placeOverlay({
      anchor: center, width: 900, height: 80, viewportWidth: 800, viewportHeight: 600, side: 'left',
    });
    expect(placement.side).toBe('bottom');
    expect(placement.overflow).toBe(false);
    expect(placement.left).toBe(12);
    expect(placement.width).toBe(776);
  });

  it('clamps into the viewport when no side fits at all', () => {
    const placement = placeOverlay({
      anchor: { left: 60, right: 90, top: 40, bottom: 60 },
      width: 150, height: 90, viewportWidth: 200, viewportHeight: 100, side: 'right',
    });
    expect(placement.overflow).toBe(true);
    expect(placement.left).toBe(38);
    expect(placement.top).toBe(12);
    expect(placement.left + placement.width).toBeLessThanOrEqual(188);
    expect(placement.top + placement.height).toBeLessThanOrEqual(88);
  });

  it('shrinks a bubble larger than the viewport and keeps margins on both axes', () => {
    const placement = placeOverlay({
      anchor, width: 2000, height: 2000, viewportWidth: 400, viewportHeight: 300, side: 'bottom',
    });
    expect(placement.width).toBe(376);
    expect(placement.height).toBe(276);
    expect(placement.left).toBe(12);
    expect(placement.top).toBe(12);
  });

  it('aligns end-and-start bubbles on the anchor edge, clamped into the viewport', () => {
    const start = placeOverlay({
      anchor, width: 160, height: 40, viewportWidth: 800, viewportHeight: 600, side: 'bottom', align: 'start',
    });
    expect(start.left).toBe(300);
    const end = placeOverlay({
      anchor, width: 160, height: 40, viewportWidth: 800, viewportHeight: 600, side: 'bottom', align: 'end',
    });
    expect(end.left).toBe(180);
  });
});

describe('clampAxis / anchoredMaxHeight', () => {
  it('clamps a box into the extent with the same margin as placement', () => {
    expect(clampAxis(-20, 100, 500)).toBe(12);
    expect(clampAxis(450, 100, 500)).toBe(388);
    expect(clampAxis(200, 100, 500)).toBe(200);
  });

  it('caps a bottom-anchored overlay at the space above it', () => {
    expect(anchoredMaxHeight(420, 360)).toBe(360);
    expect(anchoredMaxHeight(200, 360)).toBe(188);
    expect(anchoredMaxHeight(0, 360)).toBe(0);
  });
});