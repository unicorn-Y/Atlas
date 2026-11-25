// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ESCAPE_PRIORITY, hasActiveEscapeLayer, isTopEscapeLayer, pushEscapeLayer, registerEscapeHandler } from './escapeLayers';

const cleanups: Array<() => void> = [];
const push = (id: string, p: keyof typeof ESCAPE_PRIORITY) => cleanups.push(pushEscapeLayer(id, ESCAPE_PRIORITY[p]));
afterEach(() => { cleanups.splice(0).forEach((fn) => fn()); });

describe('Escape layers', () => {
  it('allows only the highest priority active handler', () => {
    push('pane', 'overlay'); push('suggestions', 'narrowOverlay');
    expect(isTopEscapeLayer(ESCAPE_PRIORITY.narrowOverlay)).toBe(false);
    expect(isTopEscapeLayer(ESCAPE_PRIORITY.overlay)).toBe(true);
  });
  it('uses most recently registered layer when priorities tie', () => {
    push('one', 'overlay'); push('two', 'overlay');
    expect(isTopEscapeLayer(ESCAPE_PRIORITY.overlay, 'one')).toBe(false);
    expect(isTopEscapeLayer(ESCAPE_PRIORITY.overlay, 'two')).toBe(true);
  });
  it('dispatches a registered window handler only after earlier handlers had a chance to prevent Escape', () => {
    const callback = vi.fn();
    const remove = registerEscapeHandler('dialog', ESCAPE_PRIORITY.overlay, callback);
    cleanups.push(remove);
    const event = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    window.dispatchEvent(event);
    expect(callback).toHaveBeenCalledTimes(1);
    expect(event.defaultPrevented).toBe(true);
    expect(hasActiveEscapeLayer()).toBe(true);
  });
});
