import { describe, expect, it } from 'vitest';
import { elementCropBox, elementScreenshotName } from './browserElementScreenshot.js';

describe('element screenshot cropping', () => {
  it('maps a CSS rect into device pixels with margin', () => {
    expect(elementCropBox({ x: 100, y: 50, width: 200, height: 40 }, 1280, 2560, 1440, 8)).toEqual({
      x: 184, y: 84, width: 432, height: 112,
    });
  });

  it('never exceeds the capture bounds', () => {
    const box = elementCropBox({ x: 1200, y: 700, width: 400, height: 300 }, 1280, 1280, 720, 8);
    expect(box.x + box.width).toBeLessThanOrEqual(1280);
    expect(box.y + box.height).toBeLessThanOrEqual(720);
  });

  it('handles missing/zero geometry without throwing', () => {
    const box = elementCropBox({ x: 0, y: 0, width: 0, height: 0 }, 0, 0);
    expect(box.width).toBeGreaterThan(0);
    expect(box.height).toBeGreaterThan(0);
  });

  it('builds a safe attachment filename', () => {
    expect(elementScreenshotName('button', '#save > span', 123)).toBe('element-button-save-span-123.png');
    expect(elementScreenshotName('', '', 1)).toBe('element-element-1.png');
  });
});
