import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { ZoomViewport } from './ZoomViewport';
import { clampZoom, fitWidthZoom, stepZoom, zoomAboutPointer, zoomPercent } from './geometry';
import { FIT_WIDTH, type ZoomLabels } from './types';

const LABELS: ZoomLabels = {
  controls: '缩放', out: '缩小', into: '放大', fitWidth: '适应宽度', reset: '重置', value: (percent) => `${percent}%`,
};

describe('zoom geometry', () => {
  it('fits content width without upscaling and never goes below the minimum', () => {
    expect(fitWidthZoom(500, 1_000, 24)).toBeCloseTo(0.476, 3);
    expect(fitWidthZoom(1_200, 800, 0)).toBe(1);
    expect(fitWidthZoom(10, 1_000, 0)).toBe(0.25);
    expect(fitWidthZoom(500, undefined)).toBe(1);
    expect(fitWidthZoom(0, 500)).toBe(1);
    expect(fitWidthZoom(500, 0)).toBe(1);
  });

  it('clamps scales and steps through the fixed zoom ladder', () => {
    expect(clampZoom(0.01)).toBe(0.25);
    expect(clampZoom(99)).toBe(4);
    expect(clampZoom(Number.NaN)).toBe(1);
    expect(stepZoom(1, 1)).toBe(1.25);
    expect(stepZoom(1, -1)).toBe(0.75);
    expect(stepZoom(4, 1)).toBe(4);
    expect(stepZoom(0.25, -1)).toBe(0.25);
    expect(zoomPercent(1.5)).toBe(150);
  });

  it('keeps the document point under the pointer while zooming', () => {
    expect(zoomAboutPointer({ scrollLeft: 100, scrollTop: 50, pointerX: 200, pointerY: 100, previousZoom: 1, nextZoom: 2 }))
      .toEqual({ scrollLeft: 400, scrollTop: 200 });
    expect(zoomAboutPointer({ scrollLeft: 40, scrollTop: 30, pointerX: 10, pointerY: 10, previousZoom: 2, nextZoom: 1 }))
      .toEqual({ scrollLeft: 15, scrollTop: 10 });
    expect(zoomAboutPointer({ scrollLeft: 7, scrollTop: 9, pointerX: 1, pointerY: 1, previousZoom: 0, nextZoom: 2 }))
      .toEqual({ scrollLeft: 7, scrollTop: 9 });
  });
});

describe('ZoomViewport', () => {
  it('renders the shared controls with fit-width selected by default', () => {
    const html = renderToStaticMarkup(<ZoomViewport preference={FIT_WIDTH} intrinsicWidth={800} labels={LABELS}
      onPreference={vi.fn()}>
      <div>page</div>
    </ZoomViewport>);
    expect(html).toContain('data-document-zoom-frame');
    expect(html).toContain('data-document-zoom-scrollport');
    expect(html).toContain('data-document-zoom-surface');
    expect(html).toContain('适应宽度');
    expect(html).toContain('100%');
    expect(html).toContain('page');
    expect(html).toContain('aria-pressed="true"');
  });

  it('renders a fixed-zoom percentage from the preference', () => {
    const html = renderToStaticMarkup(<ZoomViewport preference={{ kind: 'fixed', scale: 1.5 }} intrinsicWidth={800} labels={LABELS}
      onPreference={vi.fn()}>
      <div>page</div>
    </ZoomViewport>);
    expect(html).toContain('150%');
    expect(html).toContain('data-document-zoom-mode="fixed"');
  });
});