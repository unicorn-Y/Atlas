import { describe, expect, it, vi } from 'vitest';
import { expandWindowsEnvRefs, parseRegQueryValue, readWindowsUserEnvVar } from './windowsUserEnv.js';

describe('Windows user environment lookup', () => {
  it('parses registry output, preserving spaces in values', () => {
    expect(parseRegQueryValue('HKEY_CURRENT_USER\\Environment\n    ATLAS_HOME    REG_SZ    C:\\Users\\A B\\Atlas\n', 'atlas_home')).toBe('C:\\Users\\A B\\Atlas');
  });
  it('expands variables without case sensitivity and preserves unknown references', () => {
    expect(expandWindowsEnvRefs('%localappdata%\\Atlas;%UNKNOWN%', { LOCALAPPDATA: 'C:\\Users\\A\\AppData' })).toBe('C:\\Users\\A\\AppData\\Atlas;%UNKNOWN%');
  });
  it('reads only on Windows asynchronously and hides the registry child window', async () => {
    const exec = vi.fn(async () => 'ATLAS_HOME REG_EXPAND_SZ %ROOT%\\Atlas');
    await expect(readWindowsUserEnvVar('ATLAS_HOME', { platform: 'win32', env: { ROOT: 'D:' }, exec })).resolves.toBe('D:\\Atlas');
    expect(exec).toHaveBeenCalledWith('reg', ['query', 'HKCU\\Environment', '/v', 'ATLAS_HOME'], expect.objectContaining({ windowsHide: true, timeout: 2500 }));
    await expect(readWindowsUserEnvVar('ATLAS_HOME', { platform: 'linux', exec })).resolves.toBeNull();
  });
});
