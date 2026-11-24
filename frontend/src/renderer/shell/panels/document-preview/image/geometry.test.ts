import { describe, expect, it } from 'vitest';
import {
  MAX_SCALE,
  MIN_SCALE,
  clampPan,
  clampScale,
  displaySize,
  fitScale,
  nextZoom,
  normalizeRotation,
  panBounds,
  rotatedSize,
  zoomAboutPoint,
} from './geometry';

describe('fit and zoom steps', () => {
  it('fits large images without ever upscaling', () => {
    expect(fitScale({ width: 400, height: 300 }, { width: 800, height: 600 })).toBe(0.5);
    expect(fitScale({ width: 400, height: 400 }, { width: 800, height: 200 })).toBe(0.5);
    expect(fitScale({ width: 2000, height: 2000 }, { width: 100, height: 100 })).toBe(1);
  });

  it('accounts for padding and degenerate measurements', () => {
    expect(fitScale({ width: 420, height: 320 }, { width: 800, height: 600 }, 10)).toBe(0.5);
    expect(fitScale({ width: 0, height: 0 }, { width: 100, height: 100 })).toBe(1);
    expect(fitScale({ width: 100, height: 100 }, { width: 0, height: 0 })).toBe(1);
  });

  it('clamps scales into the supported range', () => {
    expect(clampScale(MIN_SCALE / 2)).toBe(MIN_SCALE);
    expect(clampScale(MAX_SCALE * 2)).toBe(MAX_SCALE);
    expect(clampScale(Number.NaN)).toBe(1);
    expect(clampScale(-1)).toBe(1);
  });

  it('steps through the zoom table and stops at the ends', () => {
    expect(nextZoom(1, 'in')).toBe(1.25);
    expect(nextZoom(1, 'out')).toBe(0.75);
    expect(nextZoom(MAX_SCALE, 'in')).toBe(MAX_SCALE);
    expect(nextZoom(MIN_SCALE, 'out')).toBe(MIN_SCALE);
  });
});

describe('pan math', () => {
  it('computes symmetric overflow bounds', () => {
    expect(panBounds({ width: 400, height: 300 }, { width: 200, height: 100 })).toEqual({ x: 100, y: 100 });
    expect(panBounds({ width: 100, height: 100 }, { width: 200, height: 200 })).toEqual({ x: 0, y: 0 });
  });

  it('clamps offsets and sanitizes non-finite input', () => {
    expect(clampPan({ x: 500, y: -500 }, { x: 100, y: 50 })).toEqual({ x: 100, y: -50 });
    expect(clampPan({ x: Number.NaN, y: Number.POSITIVE_INFINITY }, { x: 10, y: 10 })).toEqual({ x: 0, y: 0 });
  });
});

describe('pointer-anchored zoom', () => {
  it('keeps the content point under the cursor fixed', () => {
    const before = { scale: 1, x: 0, y: 0 };
    const point = { x: 100, y: 50 };
    const after = zoomAboutPoint(before, point, 2);
    expect(after).toEqual({ scale: 2, x: -100, y: -50 });
    const contentX = (point.x - after.x) / after.scale;
    const contentY = (point.y - after.y) / after.scale;
    expect(contentX).toBe(100);
    expect(contentY).toBe(50);
  });

  it('clamps the requested scale before applying it', () => {
    const after = zoomAboutPoint({ scale: 1, x: 10, y: 10 }, { x: 0, y: 0 }, 100);
    expect(after.scale).toBe(MAX_SCALE);
  });
});

describe('rotation math', () => {
  it('normalizes arbitrary angles', () => {
    expect(normalizeRotation(-90)).toBe(270);
    expect(normalizeRotation(450)).toBe(90);
    expect(normalizeRotation(Number.NaN)).toBe(0);
    expect(normalizeRotation(179)).toBe(180);
  });

  it('swaps dimensions for quarter turns only', () => {
    expect(rotatedSize({ width: 4, height: 2 }, 90)).toEqual({ width: 2, height: 4 });
    expect(rotatedSize({ width: 4, height: 2 }, 180)).toEqual({ width: 4, height: 2 });
    expect(displaySize({ width: 4, height: 2 }, 2, 270)).toEqual({ width: 4, height: 8 });
  });
});