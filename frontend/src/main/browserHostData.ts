/**
 * Embedded-browser data import and clear.
 *
 * `browserDataManager` in ZCode imports Chrome's cookies/localStorage into the
 * embedded browser profile and clears cache/all site data.  Atlas's Electron
 * shell owns the `persist:atlas-browser` partition, so the real operations live
 * in the main process:
 *
 * - profile discovery is pure path logic (Chrome/Edge on Windows/macOS/Linux),
 * - clearing uses Electron's `session.clearCache/clearStorageData` APIs,
 * - importing copies the source profile's `Local Storage`, `Session Storage`
 *   and `Network/Cookies` stores into the partition while no browser view is
 *   alive.  Cookie encryption remains bound to the source profile's key, so the
 *   result reports that limitation instead of silently claiming cookie login
 *   parity.
 */

import { cp, mkdir, stat } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { join } from 'node:path';

export type ChromiumBrowserName = 'chrome' | 'edge';

export interface ChromiumProfileCandidate {
  browser: ChromiumBrowserName;
  /** Profile directory name ("Default", "Profile 1", ...). */
  profile: string;
  path: string;
  cookiesPath: string;
  localStoragePath: string;
  hasCookies: boolean;
  hasLocalStorage: boolean;
}

export interface DiscoverProfilesInput {
  homeDir: string;
  platform: NodeJS.Platform | string;
  env?: Record<string, string | undefined>;
  exists?: (path: string) => boolean;
}

function profileRoots(input: DiscoverProfilesInput): Array<{ browser: ChromiumBrowserName; root: string }> {
  const home = input.homeDir;
  const env = input.env ?? {};
  if (input.platform === 'win32') {
    const local = env.LOCALAPPDATA || join(home, 'AppData', 'Local');
    return [
      { browser: 'chrome', root: join(local, 'Google', 'Chrome', 'User Data') },
      { browser: 'edge', root: join(local, 'Microsoft', 'Edge', 'User Data') },
    ];
  }
  if (input.platform === 'darwin') {
    const support = join(home, 'Library', 'Application Support');
    return [
      { browser: 'chrome', root: join(support, 'Google', 'Chrome') },
      { browser: 'edge', root: join(support, 'Microsoft Edge') },
    ];
  }
  const config = env.XDG_CONFIG_HOME || join(home, '.config');
  return [
    { browser: 'chrome', root: join(config, 'google-chrome') },
    { browser: 'edge', root: join(config, 'microsoft-edge') },
  ];
}

/** Discover Chrome/Edge profiles that actually contain a Cookies or Local Storage store. */
export function discoverChromiumProfiles(input: DiscoverProfilesInput): ChromiumProfileCandidate[] {
  const exists = input.exists ?? existsSync;
  const candidates: ChromiumProfileCandidate[] = [];
  for (const { browser, root } of profileRoots(input)) {
    if (!exists(root)) continue;
    const names = ['Default'];
    for (let index = 1; index <= 20; index += 1) names.push(`Profile ${index}`);
    for (const profile of names) {
      const path = join(root, profile);
      const cookiesPath = join(path, 'Network', 'Cookies');
      const legacyCookies = join(path, 'Cookies');
      const localStoragePath = join(path, 'Local Storage', 'leveldb');
      const hasCookies = exists(cookiesPath) || exists(legacyCookies);
      const hasLocalStorage = exists(localStoragePath);
      if (!hasCookies && !hasLocalStorage) continue;
      candidates.push({
        browser, profile, path,
        cookiesPath: exists(cookiesPath) ? cookiesPath : legacyCookies,
        localStoragePath,
        hasCookies,
        hasLocalStorage,
      });
    }
  }
  return candidates;
}

export interface BrowserDataClearOptions {
  cache: boolean;
  cookies: boolean;
  localStorage: boolean;
  sessionStorage: boolean;
  indexedDB: boolean;
  serviceWorkers: boolean;
  cacheStorage: boolean;
  filesystem: boolean;
  permissions: boolean;
  authCache: boolean;
}

export const DEFAULT_BROWSER_DATA_CLEAR: BrowserDataClearOptions = {
  cache: true, cookies: true, localStorage: true, sessionStorage: true,
  indexedDB: true, serviceWorkers: true, cacheStorage: true, filesystem: true,
  permissions: true, authCache: true,
};

/** Normalise an untrusted clear request; missing values default to the full clear. */
export function normalizeBrowserDataClearOptions(value: unknown): BrowserDataClearOptions {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return { ...DEFAULT_BROWSER_DATA_CLEAR };
  const raw = value as Record<string, unknown>;
  const result = { ...DEFAULT_BROWSER_DATA_CLEAR };
  for (const key of Object.keys(result) as Array<keyof BrowserDataClearOptions>) {
    if (typeof raw[key] === 'boolean') result[key] = raw[key] as boolean;
  }
  return result;
}

const STORAGE_KINDS = ['cookies', 'localstorage', 'sessionstorage', 'indexdb', 'serviceworkers', 'cachestorage', 'websql', 'filesystem'] as const;

export function browserDataStorageKinds(options: BrowserDataClearOptions): string[] {
  const kinds: string[] = [];
  if (options.cookies) kinds.push('cookies');
  if (options.localStorage) kinds.push('localstorage');
  if (options.sessionStorage) kinds.push('sessionstorage');
  if (options.indexedDB) kinds.push('indexdb');
  if (options.serviceWorkers) kinds.push('serviceworkers');
  if (options.cacheStorage) kinds.push('cachestorage');
  if (options.filesystem) kinds.push('filesystem');
  return kinds.filter((kind) => (STORAGE_KINDS as readonly string[]).includes(kind));
}

export interface BrowserDataSession {
  clearCache(): Promise<void>;
  clearStorageData(options?: { storages?: string[]; origin?: string }): Promise<void>;
  clearAuthCache(): Promise<void>;
  clearHostResolverCache(): Promise<void>;
  flushStorageData(): void;
  getStoragePath(): string | null;
}

export interface BrowserDataClearResult {
  ok: boolean;
  cleared: string[];
  errors: string[];
}

export interface BrowserDataImportResult {
  ok: boolean;
  profile: string;
  copied: string[];
  warnings: string[];
  errors: string[];
}

/** Real session-level clear, tolerant of partial failures but reporting them. */
export async function clearBrowserData(
  session: BrowserDataSession,
  options: BrowserDataClearOptions,
): Promise<BrowserDataClearResult> {
  const cleared: string[] = [];
  const errors: string[] = [];
  const attempt = async (label: string, run: () => Promise<void> | void) => {
    try { await run(); cleared.push(label); } catch (error) { errors.push(`${label}: ${error instanceof Error ? error.message : String(error)}`); }
  };
  if (options.cache) await attempt('cache', () => session.clearCache());
  const storages = browserDataStorageKinds(options);
  if (storages.length) await attempt('storage', () => session.clearStorageData({ storages }));
  if (options.authCache) await attempt('auth-cache', () => session.clearAuthCache());
  await attempt('dns-cache', () => session.clearHostResolverCache());
  try { session.flushStorageData(); cleared.push('flush'); } catch (error) {
    errors.push(`flush: ${error instanceof Error ? error.message : String(error)}`);
  }
  return { ok: errors.length === 0, cleared, errors };
}

const IMPORT_ENTRIES = [
  { label: 'cookies', relative: 'Network/Cookies', directory: false },
  { label: 'local-storage', relative: 'Local Storage/leveldb', directory: true },
  { label: 'session-storage', relative: 'Session Storage', directory: true },
] as const;

/**
 * Copy the source profile stores into the Electron partition directory.
 * The caller must guarantee no live BrowserView is using the partition.
 */
export async function importBrowserProfile(
  session: BrowserDataSession,
  profile: Pick<ChromiumProfileCandidate, 'profile' | 'path'>,
): Promise<BrowserDataImportResult> {
  const copied: string[] = [];
  const warnings: string[] = [];
  const errors: string[] = [];
  let targetRoot = '';
  try { targetRoot = session.getStoragePath() || ''; } catch { targetRoot = ''; }
  if (!targetRoot) {
    return { ok: false, profile: profile.profile, copied, warnings,
      errors: ['The embedded browser has no writable storage path.'] };
  }
  await mkdir(targetRoot, { recursive: true });
  for (const entry of IMPORT_ENTRIES) {
    const source = join(profile.path, ...entry.relative.split('/'));
    try {
      const info = await stat(source);
      if (entry.directory ? !info.isDirectory() : !info.isFile()) continue;
    } catch {
      warnings.push(`${entry.label}: not present in the selected profile`);
      continue;
    }
    const target = join(targetRoot, ...entry.relative.split('/'));
    try {
      await cp(source, target, {
        recursive: true,
        force: true,
        errorOnExist: false,
        filter: (path, destination) => {
          // Never copy lock files; Chromium recreates them on next launch.
          const name = path.split(/[\\/]/).pop() || '';
          return !/^(LOCK|LOG|LOG\.old)$/i.test(name) && !destination.endsWith('.tmp');
        },
      });
      copied.push(entry.label);
      if (entry.label === 'cookies') {
        warnings.push('cookies: encrypted values remain bound to the source profile key');
      }
    } catch (error) {
      errors.push(`${entry.label}: ${error instanceof Error ? error.message : String(error)}`);
    }
  }
  return { ok: errors.length === 0, profile: profile.profile, copied, warnings, errors };
}

export interface BrowserDataManagerOptions {
  session: BrowserDataSession;
  homeDir?: string;
  platform?: NodeJS.Platform | string;
  env?: Record<string, string | undefined>;
}

/** Thin facade used by the browser settings UI. */
export class BrowserDataManager {
  private readonly session: BrowserDataSession;
  private readonly homeDir: string;
  private readonly platform: NodeJS.Platform | string;
  private readonly env: Record<string, string | undefined>;

  constructor(options: BrowserDataManagerOptions) {
    this.session = options.session;
    this.homeDir = options.homeDir ?? '';
    this.platform = options.platform ?? process.platform;
    this.env = options.env ?? process.env;
  }

  listProfiles(): ChromiumProfileCandidate[] {
    if (!this.homeDir) return [];
    return discoverChromiumProfiles({ homeDir: this.homeDir, platform: this.platform, env: this.env });
  }

  clear(value: unknown): Promise<BrowserDataClearResult> {
    return clearBrowserData(this.session, normalizeBrowserDataClearOptions(value));
  }

  importProfile(profile: ChromiumProfileCandidate): Promise<BrowserDataImportResult> {
    return importBrowserProfile(this.session, profile);
  }
}
