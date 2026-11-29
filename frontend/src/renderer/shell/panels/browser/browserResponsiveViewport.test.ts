import { describe, expect, it } from 'vitest';
import {
  BROWSER_VIEWPORT_MAX_HEIGHT,
  BROWSER_VIEWPORT_MAX_WIDTH,
  BROWSER_VIEWPORT_MIN_HEIGHT,
  BROWSER_VIEWPORT_MIN_WIDTH,
  clampViewportSize,
  createViewportHistory,
  fitViewportScale,
  normalizeFreeViewportSize,
  resizeViewportByEdge,
} from './browserResponsiveViewport.js';

describe('responsive viewport free sizing', () => {
  it('normalizes finite positive sizes and clamps bounds', () => {
    expect(normalizeFreeViewportSize({ width: 800, height: 600 })).toEqual({ width: 800, height: 600 });
    expect(normalizeFreeViewportSize({ width: 0, height: 600 })).toBeNull();
    expect(normalizeFreeViewportSize({ width: '800', height: 600 })).toBeNull();
    expect(normalizeFreeViewportSize(null)).toBeNull();
    expect(clampViewportSize({ width: 1, height: 1 })).toEqual({
      width: BROWSER_VIEWPORT_MIN_WIDTH, height: BROWSER_VIEWPORT_MIN_HEIGHT,
    });
    expect(clampViewportSize({ width: 99999, height: 99999 })).toEqual({
      width: BROWSER_VIEWPORT_MAX_WIDTH, height: BROWSER_VIEWPORT_MAX_HEIGHT,
    });
  });

  it('computes a fit scale that never upscales', () => {
    expect(fitViewportScale({ width: 1000, height: 800 }, { width: 500, height: 400 })).toBe(1);
    expect(fitViewportScale({ width: 500, height: 800 }, { width: 1000, height: 400 })).toBe(0.5);
    expect(fitViewportScale({ width: 250, height: 800 }, { width: 1000, height: 400 })).toBe(0.25);
    expect(fitViewportScale({ width: 0, height: 0 }, { width: 1000, height: 400 })).toBe(1);
  });

  it('resizes from each edge with the correct direction', () => {
    const start = { width: 800, height: 600 };
    expect(resizeViewportByEdge(start, 100, 0, 'e')).toEqual({ width: 900, height: 600 });
    expect(resizeViewportByEdge(start, -100, 0, 'e')).toEqual({ width: 700, height: 600 });
    expect(resizeViewportByEdge(start, -50, 0, 'w')).toEqual({ width: 850, height: 600 });
    expect(resizeViewportByEdge(start, 0, 100, 's')).toEqual({ width: 800, height: 700 });
    expect(resizeViewportByEdge(start, 0, -100, 'n')).toEqual({ width: 800, height: 700 });
    expect(resizeViewportByEdge(start, 100, 100, 'se')).toEqual({ width: 900, height: 700 });
    expect(resizeViewportByEdge(start, -100, -100, 'nw')).toEqual({ width: 900, height: 700 });
    expect(resizeViewportByEdge({ width: 320, height: 240 }, -500, -500, 'se'))
      .toEqual({ width: BROWSER_VIEWPORT_MIN_WIDTH, height: BROWSER_VIEWPORT_MIN_HEIGHT });
  });

  it('tracks a bounded undo history', () => {
    const history = createViewportHistory(3);
    history.push({ width: 800, height: 600 });
    history.push({ width: 900, height: 700 });
    expect(history.current()).toEqual({ width: 900, height: 700 });
    expect(history.undo()).toEqual({ width: 800, height: 600 });
    history.push({ width: 1000, height: 800 });
    expect(history.undo()).toEqual({ width: 800, height: 600 });
    expect(history.undo()).toBeNull();
  });
});
