import { describe, expect, it } from 'vitest';
import { isRunnablePath } from './executableOpenGuard.js';

describe('isRunnablePath', () => {
  it('detects NFKC suffixes, Windows trimming, and alternate data streams', () => {
    expect(isRunnablePath('C:\\temp\\bad.ｅｘｅ', { platform: 'win32' })).toBe(true);
    expect(isRunnablePath('C:\\temp\\bad.exe. ', { platform: 'win32' })).toBe(true);
    expect(isRunnablePath('C:\\temp\\bad.exe:payload', { platform: 'win32' })).toBe(true);
  });

  it('checks the resolved symlink target as well as the supplied path', () => {
    expect(isRunnablePath('C:\\temp\\document.txt', {
      platform: 'win32',
      realpath: () => 'C:\\temp\\payload.exe',
    })).toBe(true);
  });

  it('does not classify ordinary paths as runnable', () => {
    expect(isRunnablePath('C:\\temp\\notes.txt', { platform: 'win32' })).toBe(false);
  });
});
