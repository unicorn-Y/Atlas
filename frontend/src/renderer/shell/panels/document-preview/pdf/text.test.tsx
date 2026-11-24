// @vitest-environment happy-dom
import { describe, expect, it, vi } from 'vitest';
import { pdfTextRenderer } from './text';

function pageWith(items: unknown[]): { page: never; cleanup: ReturnType<typeof vi.fn> } {
  const cleanup = vi.fn();
  return {
    page: {
      getTextContent: async () => ({ items }),
      cleanup,
    } as never,
    cleanup,
  };
}

const VIEWPORT = {
  width: 600, height: 800, scale: 1, userUnit: 1,
  transform: [1, 0, 0, 1, 0, 0],
  clone: () => VIEWPORT,
};

describe('pdfTextRenderer', () => {
  it('lays out transparent selectable spans that match the viewport transform', async () => {
    const host = document.createElement('div');
    const { page } = pageWith([
      { str: 'Hello', transform: [1, 0, 0, 10, 10, 20], width: 30, height: 10 },
      { str: '世界', transform: [1, 0, 0, 10, 10, 40], width: 20, height: 10 },
    ]);
    const render = pdfTextRenderer(host);
    const task = render(page as never, VIEWPORT as never);
    await task.promise;
    const layer = host.querySelector<HTMLElement>('.pdf-text-layer');
    expect(layer).not.toBeNull();
    const spans = layer?.querySelectorAll('span') ?? [];
    expect(spans).toHaveLength(2);
    expect(spans[0]?.textContent).toBe('Hello');
    expect(spans[0]?.style.left).toBe('10px');
    expect(spans[0]?.style.top).toBe('10px');
    expect(spans[0]?.style.color).toBe('transparent');
    expect(spans[1]?.textContent).toBe('世界');
    task.cancel();
    expect(host.querySelector('.pdf-text-layer')).toBeNull();
  });

  it('never attaches a layer cancelled before text layout finishes', async () => {
    const host = document.createElement('div');
    const { page } = pageWith([{ str: 'late', transform: [1, 0, 0, 1, 0, 0], width: 10, height: 10 }]);
    const render = pdfTextRenderer(host);
    const task = render(page as never, VIEWPORT as never);
    task.cancel();
    await task.promise;
    expect(host.querySelector('.pdf-text-layer')).toBeNull();
  });

  it('ignores marked-content entries and non-positive font sizes', async () => {
    const host = document.createElement('div');
    const { page } = pageWith([
      { type: 'beginMarkedContent' },
      { str: 'zero', transform: [0, 0, 0, 0, 0, 0], width: 0, height: 0 },
    ]);
    const render = pdfTextRenderer(host);
    await render(page as never, VIEWPORT as never).promise;
    expect(host.querySelectorAll('span')).toHaveLength(0);
  });
});