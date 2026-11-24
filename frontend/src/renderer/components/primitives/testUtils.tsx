/** Shared DOM harness for the primitives' vitest files (happy-dom). */
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const mounted: Array<{ container: HTMLDivElement; root: Root }> = [];

export function mount(node: ReactNode): { container: HTMLDivElement; root: Root } {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted.push({ container, root });
  act(() => root.render(node));
  return { container, root };
}

/** Unmount everything this file mounted and remove its container. */
export function cleanup(): void {
  for (const { container, root } of mounted.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
}

export function click(element: Element): void {
  act(() => { (element as HTMLElement).click(); });
}

export function press(element: Element, key: string, init: KeyboardEventInit = {}): void {
  act(() => {
    element.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...init }));
  });
}

export function pointer(element: Element, type: 'pointerenter' | 'pointerleave' | 'pointerdown' | 'pointerover' | 'pointerout', init: PointerEventInit = {}): void {
  act(() => {
    element.dispatchEvent(new PointerEvent(type, { bubbles: true, cancelable: true, pointerType: 'mouse', ...init }));
  });
}

export function rect(element: Element, box: { left: number; top: number; width: number; height: number }): void {
  element.getBoundingClientRect = () => ({
    left: box.left, top: box.top, right: box.left + box.width, bottom: box.top + box.height,
    width: box.width, height: box.height, x: box.left, y: box.top, toJSON: () => ({}),
  }) as DOMRect;
}