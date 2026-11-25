import { describe, expect, it, vi } from 'vitest';
import { createStreamThrottle, type ThrottleWindowLike } from './streamThrottle.js';

function fakeWindow(visible: boolean, minimized = false) {
  const apply = vi.fn();
  const window: ThrottleWindowLike = { isDestroyed: () => false, isVisible: () => visible, isMinimized: () => minimized,
    webContents: { isDestroyed: () => false, setBackgroundThrottling: apply } };
  return { window, apply };
}

describe('stream throttle', () => {
  it('unthrottles only visible windows while busy and restores after the idle grace period', () => {
    vi.useFakeTimers();
    const visible = fakeWindow(true); const hidden = fakeWindow(false);
    const throttle = createStreamThrottle(); throttle.register(visible.window); throttle.register(hidden.window);
    throttle.update(true);
    expect(visible.apply).toHaveBeenLastCalledWith(false); expect(hidden.apply).toHaveBeenLastCalledWith(true);
    throttle.update(false); vi.advanceTimersByTime(4999); expect(visible.apply).toHaveBeenLastCalledWith(false);
    expect(hidden.apply).toHaveBeenLastCalledWith(true);
    vi.advanceTimersByTime(1); expect(visible.apply).toHaveBeenLastCalledWith(true);
    vi.useRealTimers();
  });
  it('resets the idle timer on resumed work and disposes listeners/timer state', () => {
    vi.useFakeTimers(); const item = fakeWindow(true); const throttle = createStreamThrottle();
    throttle.register(item.window); throttle.update(true); throttle.update(false); vi.advanceTimersByTime(4000);
    throttle.update(true); vi.advanceTimersByTime(5000); expect(throttle.isUnthrottled()).toBe(true);
    throttle.dispose(); expect(throttle.isUnthrottled()).toBe(false); vi.useRealTimers();
  });
});
