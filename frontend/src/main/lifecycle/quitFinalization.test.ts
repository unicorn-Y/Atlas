import { describe, expect, it, vi } from 'vitest';
import { createQuitFinalization } from './quitFinalization.js';

describe('quit finalization', () => {
  it('arms 10 second Windows hard exit and allows quit to cancel it', () => {
    vi.useFakeTimers(); const hardExit = vi.fn(); const finalization = createQuitFinalization({ isWindows: true, hardExit });
    finalization.arm(); vi.advanceTimersByTime(9999); expect(hardExit).not.toHaveBeenCalled();
    finalization.cancel(); vi.advanceTimersByTime(1); expect(hardExit).not.toHaveBeenCalled(); vi.useRealTimers();
  });
  it('does not arm on other platforms', () => {
    const schedule = vi.fn(); createQuitFinalization({ isWindows: false, hardExit: vi.fn(), schedule }).arm(); expect(schedule).not.toHaveBeenCalled();
  });
});
