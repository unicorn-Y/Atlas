// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { HoverCard } from './HoverCard';
import { cleanup, click, mount, pointer, rect } from './testUtils';

afterEach(() => { cleanup(); vi.useRealTimers(); });

describe('HoverCard', () => {
  it('opens after the hover dwell, exposes a labelled dialog and closes on Escape', () => {
    vi.useFakeTimers();
    const { container } = mount(<HoverCard label="步骤详情" content={<p>读取了 3 个文件</p>} delayMs={80}>
      <button type="button">详情</button>
    </HoverCard>);
    const anchor = container.querySelector('button')!;
    pointer(anchor, 'pointerover');
    act(() => { vi.advanceTimersByTime(79); });
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();
    act(() => { vi.advanceTimersByTime(1); });
    const card = document.body.querySelector('[role="dialog"]')!;
    expect(card.getAttribute('aria-label')).toBe('步骤详情');
    expect(card.textContent).toContain('读取了 3 个文件');
    act(() => {
      document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    });
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();
  });

  it('opens on pointer/focus entry and stays pinned after a click', () => {
    const { container } = mount(<HoverCard label="引用" content="引用详情" delayMs={0} openOnClick>
      <button type="button">引用</button>
    </HoverCard>);
    const anchor = container.querySelector('button')!;
    pointer(anchor, 'pointerover');
    expect(document.body.querySelector('[role="dialog"]')).not.toBeNull();
    click(anchor);
    pointer(anchor, 'pointerout');
    // Pinning survives the pointer leaving.
    expect(document.body.querySelector('[role="dialog"]')).not.toBeNull();
  });

  it('clamps its measured bubble inside the viewport', () => {
    // Anchor near the right edge and a card too tall for any side: only the
    // viewport-bounded fallback remains.
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 800 });
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 600 });
    const { container } = mount(<HoverCard label="边界" content="内容" delayMs={0} side="right">
      <button type="button">目标</button>
    </HoverCard>);
    const anchor = container.querySelector('button')!;
    rect(anchor, { left: 700, top: 300, width: 60, height: 24 });
    pointer(anchor, 'pointerover');
    const card = document.body.querySelector('[role="dialog"]') as HTMLElement;
    rect(card, { left: 0, top: 0, width: 900, height: 700 });
    return new Promise<void>((resolve) => {
      requestAnimationFrame(() => {
        expect(card.style.left).toBe('12px');
        expect(card.style.top).toBe('12px');
        expect(card.style.visibility).toBe('visible');
        expect(card.dataset.overflow).toBe('true');
        resolve();
      });
    });
  });
});