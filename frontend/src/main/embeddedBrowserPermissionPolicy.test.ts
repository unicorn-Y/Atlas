import { describe, expect, it, vi } from 'vitest';
import {
  BROWSER_SITE_PERMISSION_KEY,
  EmbeddedBrowserPermissionPolicy,
  normalizeSitePermissionOrigin,
  type SitePermissionPrompt,
  type SitePermissionStorage,
} from './embeddedBrowserPermissionPolicy.js';

function memoryStorage(): SitePermissionStorage & { values: Map<string, string> } {
  const values = new Map<string, string>();
  return {
    values,
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => { values.set(key, value); },
  };
}

describe('site permission origin normalization', () => {
  it('keeps scheme/host/port and rejects paths, credentials and non-web schemes', () => {
    expect(normalizeSitePermissionOrigin('https://Example.test:443/')).toBe('https://example.test');
    expect(normalizeSitePermissionOrigin('http://localhost:3000')).toBe('http://localhost:3000');
    expect(normalizeSitePermissionOrigin('https://example.test/path')).toBeNull();
    expect(normalizeSitePermissionOrigin('https://user:pass@example.test/')).toBeNull();
    expect(normalizeSitePermissionOrigin('file:///C:/secret.txt')).toBeNull();
    expect(normalizeSitePermissionOrigin('javascript:alert(1)')).toBeNull();
  });
});

describe('embedded browser permission policy', () => {
  it('denies unknown permissions and asks for a known web permission by default', () => {
    const policy = new EmbeddedBrowserPermissionPolicy();
    expect(policy.check('https://example.test', 'geolocation')).toBe('ask');
    expect(policy.check('https://example.test', 'not-a-permission')).toBe('denied');
    expect(policy.check('file:///C:/secret.txt', 'geolocation')).toBe('denied');
  });

  it('allows once for the session without persisting, and allow-site persists', async () => {
    const storage = memoryStorage();
    const prompts: SitePermissionPrompt[] = [];
    const policy = new EmbeddedBrowserPermissionPolicy({
      storage,
      promptTimeoutMs: 5000,
      onPrompt: (prompt) => prompts.push(prompt),
    });
    const once = policy.request('https://example.test', 'clipboard-read');
    expect(prompts).toHaveLength(1);
    expect(policy.resolve(prompts[0].id, { choice: 'allow-once' })).toBe(true);
    expect(await once).toEqual({ choice: 'allow-once' });
    expect(policy.isAllowed('https://example.test', 'clipboard-read')).toBe(true);
    expect(storage.values.get(BROWSER_SITE_PERMISSION_KEY)).toBeUndefined();
    // A fresh instance has no session grant.
    const reloaded = new EmbeddedBrowserPermissionPolicy({ storage });
    expect(reloaded.check('https://example.test', 'clipboard-read')).toBe('ask');

    expect(policy.set('https://example.test', 'notifications', true)).toEqual({ notifications: true });
    const persisted = new EmbeddedBrowserPermissionPolicy({ storage });
    expect(persisted.isAllowed('https://example.test', 'notifications')).toBe(true);
  });

  it('denies on explicit deny and ignores stale prompt ids', async () => {
    const prompts: SitePermissionPrompt[] = [];
    const policy = new EmbeddedBrowserPermissionPolicy({
      onPrompt: (prompt) => prompts.push(prompt),
      promptTimeoutMs: 5000,
    });
    const request = policy.request('https://example.test', 'media', { mediaTypes: ['audio'] });
    expect(prompts[0].mediaTypes).toEqual(['audio']);
    expect(policy.resolve(999, { choice: 'allow-once' })).toBe(false);
    expect(policy.resolve(prompts[0].id, { choice: 'deny' })).toBe(true);
    expect(await request).toEqual({ choice: 'deny' });
    expect(policy.isAllowed('https://example.test', 'media')).toBe(false);
  });

  it('fails closed when no prompt sink exists and on timeout', async () => {
    vi.useFakeTimers();
    try {
      const noSink = new EmbeddedBrowserPermissionPolicy();
      expect(await noSink.request('https://example.test', 'geolocation')).toBeNull();

      const prompts: SitePermissionPrompt[] = [];
      const policy = new EmbeddedBrowserPermissionPolicy({
        onPrompt: (prompt) => prompts.push(prompt),
        promptTimeoutMs: 1000,
      });
      const request = policy.request('https://example.test', 'display-capture', {
        sources: [{ id: 'screen:1', name: 'Display 1' }],
      });
      expect(prompts[0].sources).toEqual([{ id: 'screen:1', name: 'Display 1' }]);
      vi.advanceTimersByTime(1001);
      expect(await request).toBeNull();
      expect(policy.pendingPrompts()).toEqual([]);
      expect(policy.isAllowed('https://example.test', 'display-capture')).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('carries a chosen device id back to the main process', async () => {
    const prompts: SitePermissionPrompt[] = [];
    const policy = new EmbeddedBrowserPermissionPolicy({
      onPrompt: (prompt) => prompts.push(prompt),
      promptTimeoutMs: 5000,
    });
    const request = policy.request('https://example.test', 'usb', {
      devices: [{ id: 'usb-1', name: 'Keyboard' }, { id: 'usb-2', name: 'Drive' }],
    });
    policy.resolve(prompts[0].id, { choice: 'allow-once', deviceId: 'usb-2' });
    expect(await request).toEqual({ choice: 'allow-once', deviceId: 'usb-2' });
  });

  it('clears remembered grants for one origin or all origins', () => {
    const storage = memoryStorage();
    const policy = new EmbeddedBrowserPermissionPolicy({ storage });
    policy.set('https://one.example.test', 'geolocation', true);
    policy.set('https://two.example.test', 'geolocation', true);
    expect(policy.clear('https://one.example.test')).toBe(1);
    expect(policy.isAllowed('https://one.example.test', 'geolocation')).toBe(false);
    expect(policy.isAllowed('https://two.example.test', 'geolocation')).toBe(true);
    expect(policy.clear()).toBe(1);
    expect(policy.isAllowed('https://two.example.test', 'geolocation')).toBe(false);
  });

  it('ignores corrupt persisted payloads', () => {
    const storage = memoryStorage();
    storage.values.set(BROWSER_SITE_PERMISSION_KEY, '{not json');
    const policy = new EmbeddedBrowserPermissionPolicy({ storage });
    expect(policy.check('https://example.test', 'geolocation')).toBe('ask');
    storage.values.set(BROWSER_SITE_PERMISSION_KEY, JSON.stringify({
      'https://example.test': { geolocation: true, bogus: true },
      'not a url': { geolocation: true },
    }));
    const sanitized = new EmbeddedBrowserPermissionPolicy({ storage });
    expect(sanitized.isAllowed('https://example.test', 'geolocation')).toBe(true);
    expect(sanitized.check('https://example.test', 'bogus')).toBe('denied');
  });
});