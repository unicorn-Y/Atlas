import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import { consumeExpectedExit, createExpectedExitStore, describeCrashReason, installCrashForensics, isExpectedTransition, markExpectedTransition } from './crashForensics.js';

describe('crash forensics', () => {
  it('records and flushes uncaught and rejected failures; fatal exception invokes exit', () => {
    const listeners = new Map<string, (value: unknown) => void>();
    const log = vi.fn(); const flush = vi.fn(); const fatalExit = vi.fn();
    installCrashForensics({ target: { on: (event, listener) => listeners.set(event, listener) }, log, flush, fatalExit });
    listeners.get('uncaughtException')!(new Error('boom'));
    listeners.get('unhandledRejection')!('reject');
    expect(log).toHaveBeenCalledTimes(2); expect(flush).toHaveBeenCalledTimes(2); expect(fatalExit).toHaveBeenCalledWith(1);
  });
  it('marks expected transitions and consumes persisted markers once via the injected reader', () => {
    expect(isExpectedTransition(markExpectedTransition(new Error('restart')))).toBe(true);
    const consumeExpectedExitFn = vi.fn(() => 'update-restart');
    expect(consumeExpectedExit({ consumeExpectedExit: consumeExpectedExitFn })).toBe('update-restart');
    expect(consumeExpectedExitFn).toHaveBeenCalledOnce();
  });
  it('persists static expected-exit reasons atomically and consumes them once', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-crash-intent-'));
    try {
      const store = createExpectedExitStore(dir);
      store.mark('release-update');
      expect(store.consume()).toBe('release-update');
      expect(store.consume()).toBeNull();
    } finally { fs.rmSync(dir, { recursive: true, force: true }); }
  });
  it('does not expose arbitrary rejection values or error messages in the diagnostic', () => {
    expect(describeCrashReason({ secret: 'token-123' })).toBe('[object rejection]');
    expect(describeCrashReason(new Error('password=private'))).not.toContain('password=private');
  });
});
