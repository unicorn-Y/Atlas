import { mkdtemp, mkdir, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import {
  DEFAULT_BROWSER_DATA_CLEAR,
  BrowserDataManager,
  clearBrowserData,
  discoverChromiumProfiles,
  importBrowserProfile,
  normalizeBrowserDataClearOptions,
} from './browserHostData.js';

describe('Chromium profile discovery', () => {
  it('finds Windows Chrome and Edge profiles with stores', async () => {
    const home = await mkdtemp(join(tmpdir(), 'atlas-profiles-'));
    const chromeDefault = join(home, 'AppData', 'Local', 'Google', 'Chrome', 'User Data', 'Default');
    const edgeProfile = join(home, 'AppData', 'Local', 'Microsoft', 'Edge', 'User Data', 'Profile 1');
    await mkdir(join(chromeDefault, 'Network'), { recursive: true });
    await writeFile(join(chromeDefault, 'Network', 'Cookies'), 'cookie-db');
    await mkdir(join(edgeProfile, 'Local Storage', 'leveldb'), { recursive: true });
    const profiles = discoverChromiumProfiles({ homeDir: home, platform: 'win32', env: {} });
    expect(profiles.map((item) => `${item.browser}:${item.profile}`)).toEqual([
      'chrome:Default', 'edge:Profile 1',
    ]);
    expect(profiles[0]!.hasCookies).toBe(true);
    expect(profiles[1]!.hasLocalStorage).toBe(true);
  });

  it('returns nothing when the roots are absent', () => {
    expect(discoverChromiumProfiles({ homeDir: '/nonexistent/atlas', platform: 'linux', env: {},
      exists: () => false })).toEqual([]);
  });
});

describe('browser data clearing', () => {
  it('normalizes unknown input to a full clear and honors explicit flags', () => {
    expect(normalizeBrowserDataClearOptions(null)).toEqual(DEFAULT_BROWSER_DATA_CLEAR);
    const partial = normalizeBrowserDataClearOptions({ cache: false, cookies: false });
    expect(partial.cache).toBe(false);
    expect(partial.cookies).toBe(false);
    expect(partial.localStorage).toBe(true);
  });

  it('calls the real session APIs and reports partial failures', async () => {
    const calls: string[] = [];
    const session = {
      clearCache: vi.fn(async () => { calls.push('cache'); }),
      clearStorageData: vi.fn(async () => { calls.push('storage'); }),
      clearAuthCache: vi.fn(async () => { calls.push('auth'); }),
      clearHostResolverCache: vi.fn(async () => { calls.push('dns'); }),
      flushStorageData: vi.fn(() => { calls.push('flush'); }),
      getStoragePath: () => '',
    };
    const result = await clearBrowserData(session, normalizeBrowserDataClearOptions({}));
    expect(result.ok).toBe(true);
    expect(calls).toEqual(['cache', 'storage', 'auth', 'dns', 'flush']);
    session.clearCache.mockRejectedValueOnce(new Error('cache locked'));
    const degraded = await clearBrowserData(session, normalizeBrowserDataClearOptions({}));
    expect(degraded.ok).toBe(false);
    expect(degraded.errors[0]).toContain('cache locked');
  });

  it('imports local storage and cookie stores into the partition', async () => {
    const root = await mkdtemp(join(tmpdir(), 'atlas-import-'));
    const profilePath = join(root, 'Default');
    const partition = join(root, 'partition');
    await mkdir(join(profilePath, 'Local Storage', 'leveldb'), { recursive: true });
    await writeFile(join(profilePath, 'Local Storage', 'leveldb', '000003.log'), 'data');
    await mkdir(join(profilePath, 'Network'), { recursive: true });
    await writeFile(join(profilePath, 'Network', 'Cookies'), 'cookies');
    const session = {
      clearCache: async () => undefined,
      clearStorageData: async () => undefined,
      clearAuthCache: async () => undefined,
      clearHostResolverCache: async () => undefined,
      flushStorageData: () => undefined,
      getStoragePath: () => partition,
    };
    const result = await importBrowserProfile(session, { profile: 'Default', path: profilePath });
    expect(result.ok).toBe(true);
    expect(result.copied).toEqual(expect.arrayContaining(['cookies', 'local-storage']));
    expect(result.warnings.join(' ')).toContain('encrypted values');
  });

  it('manager lists discovered profiles from its home directory', async () => {
    const home = await mkdtemp(join(tmpdir(), 'atlas-manager-'));
    const profile = join(home, '.config', 'google-chrome', 'Default', 'Local Storage', 'leveldb');
    await mkdir(profile, { recursive: true });
    const manager = new BrowserDataManager({
      session: {
        clearCache: async () => undefined, clearStorageData: async () => undefined,
        clearAuthCache: async () => undefined, clearHostResolverCache: async () => undefined,
        flushStorageData: () => undefined, getStoragePath: () => '',
      },
      homeDir: home, platform: 'linux', env: { XDG_CONFIG_HOME: join(home, '.config') },
    });
    expect(manager.listProfiles().map((item) => item.browser)).toEqual(['chrome']);
  });
});
