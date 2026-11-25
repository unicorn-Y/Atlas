import { describe, expect, it } from 'vitest';
import { hiddenWindowsChildOptions, shouldAllowWindowFocus, shouldRetryWithSoftwareRendering } from './windowsRuntimeGuard.js';

describe('Windows runtime guard', () => {
  it('hides Windows child consoles and leaves explicit options/platforms untouched', () => {
    expect(hiddenWindowsChildOptions({}, 'win32')).toEqual({ windowsHide: true });
    expect(hiddenWindowsChildOptions({ windowsHide: false }, 'win32')).toEqual({ windowsHide: false });
    expect(hiddenWindowsChildOptions({}, 'linux')).toEqual({});
  });
  it('does not permit unsolicited focus theft', () => {
    expect(shouldAllowWindowFocus({ appIsFocused: false, windowIsFocused: false })).toBe(false);
    expect(shouldAllowWindowFocus({ appIsFocused: true, windowIsFocused: false })).toBe(true);
    expect(shouldAllowWindowFocus({ appIsFocused: false, windowIsFocused: false, explicitUserAction: true })).toBe(true);
  });
  it('allows one Windows GPU software-render retry only for known crash signatures', () => {
    expect(shouldRetryWithSoftwareRendering({ platform: 'win32', processType: 'GPU', exitCode: -2147483645 })).toBe(true);
    expect(shouldRetryWithSoftwareRendering({ platform: 'win32', processType: 'gpu-process', exitCode: '3221226505' })).toBe(false);
    expect(shouldRetryWithSoftwareRendering({ platform: 'win32', processType: 'GPU', exitCode: '3221226505' })).toBe(true);
    expect(shouldRetryWithSoftwareRendering({ platform: 'win32', processType: 'GPU', exitCode: -1 })).toBe(false);
    expect(shouldRetryWithSoftwareRendering({ platform: 'win32', processType: 'GPU', exitCode: -2147483645, alreadyRetried: true })).toBe(false);
    expect(shouldRetryWithSoftwareRendering({ platform: 'linux', processType: 'GPU', exitCode: -2147483645 })).toBe(false);
  });
});
