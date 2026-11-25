import { EventEmitter } from 'node:events';
import { describe, expect, it, vi } from 'vitest';
import { TASKKILL_TIMEOUT_MS, waitForTaskkill } from './backendProcess.js';

describe('taskkill timeout', () => {
  it('resolves when the child emits close', async () => {
    const child = new EventEmitter(); const promise = waitForTaskkill(child as never);
    child.emit('close'); await expect(promise).resolves.toBeUndefined();
  });
  it('resolves after the hard timeout when taskkill hangs', async () => {
    vi.useFakeTimers(); const child = new EventEmitter(); const promise = waitForTaskkill(child as never);
    expect(TASKKILL_TIMEOUT_MS).toBe(5000);
    await vi.advanceTimersByTimeAsync(TASKKILL_TIMEOUT_MS);
    await expect(promise).resolves.toBeUndefined(); vi.useRealTimers();
  });
});
