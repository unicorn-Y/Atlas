import { describe, expect, it } from 'vitest';
import { browserPermissionOrigin, normalizeBrowserSitePermissions } from './webviewPolicy.js';

describe('built-in browser site permissions', () => {
  it('canonicalizes an HTTP origin and rejects non-web or credential URLs', () => {
    expect(browserPermissionOrigin('https://example.test/path?q=1')).toBe('https://example.test');
    expect(browserPermissionOrigin('file:///secret')).toBeNull();
    expect(browserPermissionOrigin('https://user:pass@example.test')).toBeNull();
  });

  it('keeps only known explicit booleans for canonical origins', () => {
    expect(normalizeBrowserSitePermissions({
      'https://example.test/path': { notifications: true, geolocation: false, arbitrary: true },
      'file:///tmp': { media: true },
    })).toEqual({ 'https://example.test': { notifications: true, geolocation: false } });
  });
});
