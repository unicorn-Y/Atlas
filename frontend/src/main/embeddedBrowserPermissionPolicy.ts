/**
 * Embedded-browser site permission policy (ZCode permission-governance parity).
 *
 * The main process consults this policy from Electron's permission request /
 * check handlers.  Unknown origins and unknown permissions stay denied; a
 * known permission is `ask` until the user chooses allow-once, allow-site or
 * deny.  Prompts are delivered to the BrowserPanel bubble and time out to
 * deny, so a crashed renderer can never leave a permission allowed.
 *
 * The store is origin-keyed and only stores booleans, matching the existing
 * `browser-site-permissions.json` file.
 */

export const EMBEDDED_BROWSER_PERMISSIONS = [
  'notifications',
  'geolocation',
  'clipboard-read',
  'clipboard-write',
  'media',
  'display-capture',
  'hid',
  'usb',
  'serial',
  'bluetooth',
  'midi',
  'midi-sysex',
  'idle-detection',
  'speaker-selection',
  'window-management',
  'keyboard-lock',
  'storage-access',
  'file-system',
  'fullscreen',
  'pointer-lock',
] as const;

export type EmbeddedBrowserPermission = typeof EMBEDDED_BROWSER_PERMISSIONS[number];
export type SitePermissionChoice = 'allow-once' | 'allow-site' | 'deny';
export type SitePermissionCheck = 'allowed' | 'denied' | 'ask';

export interface SitePermissionDevice {
  id: string;
  name: string;
}

export interface SitePermissionPrompt {
  id: number;
  origin: string;
  permission: EmbeddedBrowserPermission;
  mediaTypes: string[];
  devices: SitePermissionDevice[];
  /** Present for display-capture prompts; the renderer renders a source picker. */
  sources?: SitePermissionDevice[];
  requestedAt: number;
}

export interface SitePermissionResponse {
  choice: SitePermissionChoice;
  deviceId?: string;
}

export interface SitePermissionStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export const BROWSER_SITE_PERMISSION_KEY = 'atlas.browser.sitePermissions.v1';

const PERMISSION_SET = new Set<string>(EMBEDDED_BROWSER_PERMISSIONS);
const SESSION_KEY = Symbol('sessionGrants');

/** Canonical `scheme://host[:port]` origin, or null for anything else. */
export function normalizeSitePermissionOrigin(value: unknown): string | null {
  if (typeof value !== 'string' || !value.trim() || value.length > 2048) return null;
  try {
    const parsed = new URL(value.trim());
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
    if (!parsed.hostname || parsed.username || parsed.password) return null;
    if (parsed.pathname !== '/' && parsed.pathname !== '') return null;
    if (parsed.search || parsed.hash) return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

export function isEmbeddedBrowserPermission(value: unknown): value is EmbeddedBrowserPermission {
  return typeof value === 'string' && PERMISSION_SET.has(value);
}

type StoredState = Record<string, Partial<Record<EmbeddedBrowserPermission, boolean>>>;

function sanitizeStored(raw: unknown): StoredState {
  const state: StoredState = {};
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return state;
  for (const [originValue, permissions] of Object.entries(raw as Record<string, unknown>)) {
    const origin = normalizeSitePermissionOrigin(originValue);
    if (!origin || !permissions || typeof permissions !== 'object' || Array.isArray(permissions)) continue;
    const record: Partial<Record<EmbeddedBrowserPermission, boolean>> = {};
    for (const [permission, allowed] of Object.entries(permissions as Record<string, unknown>)) {
      if (!isEmbeddedBrowserPermission(permission) || typeof allowed !== 'boolean') continue;
      if (allowed) record[permission] = true;
    }
    if (Object.keys(record).length) state[origin] = record;
  }
  return state;
}

export interface EmbeddedBrowserPermissionPolicyOptions {
  storage?: SitePermissionStorage;
  now?: () => number;
  promptTimeoutMs?: number;
  onPrompt?: (prompt: SitePermissionPrompt) => void;
  load?: () => unknown;
  save?: (state: StoredState) => void;
}

interface PendingPrompt {
  prompt: SitePermissionPrompt;
  resolve: (response: SitePermissionResponse | null) => void;
  timer: ReturnType<typeof setTimeout> | null;
}

export class EmbeddedBrowserPermissionPolicy {
  private readonly state: StoredState;
  private readonly sessionGrants = new Set<string>();
  private readonly pending = new Map<number, PendingPrompt>();
  private readonly now: () => number;
  private readonly promptTimeoutMs: number;
  private readonly onPrompt: ((prompt: SitePermissionPrompt) => void) | undefined;
  private readonly save: ((state: StoredState) => void) | undefined;
  private readonly storage: SitePermissionStorage | undefined;
  private nextPromptId = 1;

  constructor(options: EmbeddedBrowserPermissionPolicyOptions = {}) {
    this.now = options.now ?? Date.now;
    this.promptTimeoutMs = Math.max(1000, Math.min(120_000, options.promptTimeoutMs ?? 30_000));
    this.onPrompt = options.onPrompt;
    this.save = options.save;
    this.storage = options.storage;
    if (options.load) {
      this.state = sanitizeStored(options.load());
    } else if (options.storage) {
      try {
        const raw = options.storage.getItem(BROWSER_SITE_PERMISSION_KEY);
        this.state = raw ? sanitizeStored(JSON.parse(raw)) : {};
      } catch {
        this.state = {};
      }
    } else {
      this.state = {};
    }
  }

  private key(origin: string, permission: EmbeddedBrowserPermission): string {
    return `${origin}|${permission}`;
  }

  check(origin: unknown, permission: unknown): SitePermissionCheck {
    const canonical = normalizeSitePermissionOrigin(origin);
    if (!canonical || !isEmbeddedBrowserPermission(permission)) return 'denied';
    if (this.state[canonical]?.[permission] === true) return 'allowed';
    if (this.sessionGrants.has(this.key(canonical, permission))) return 'allowed';
    return 'ask';
  }

  isAllowed(origin: unknown, permission: unknown): boolean {
    return this.check(origin, permission) === 'allowed';
  }

  /** Raw site policy for the settings panel (`origin -> {permission: true}`). */
  get(origin: unknown): Record<string, boolean> {
    const canonical = normalizeSitePermissionOrigin(origin);
    if (!canonical) return {};
    return { ...(this.state[canonical] ?? {}) };
  }

  snapshot(): StoredState {
    return JSON.parse(JSON.stringify(this.state)) as StoredState;
  }

  set(origin: unknown, permission: unknown, allowed: boolean): Record<string, boolean> {
    const canonical = normalizeSitePermissionOrigin(origin);
    if (!canonical || !isEmbeddedBrowserPermission(permission)) return {};
    const record = { ...(this.state[canonical] ?? {}) };
    if (allowed) record[permission] = true;
    else delete record[permission];
    if (Object.keys(record).length) this.state[canonical] = record;
    else delete this.state[canonical];
    if (!allowed) this.sessionGrants.delete(this.key(canonical, permission));
    this.persist();
    return { ...record };
  }

  clear(origin?: string): number {
    const canonical = origin === undefined ? undefined : normalizeSitePermissionOrigin(origin);
    if (origin !== undefined && !canonical) return 0;
    let removed = 0;
    if (canonical) {
      removed = this.state[canonical] ? 1 : 0;
      delete this.state[canonical];
    } else {
      removed = Object.keys(this.state).length;
      for (const key of Object.keys(this.state)) delete this.state[key];
    }
    for (const key of [...this.sessionGrants]) {
      if (!canonical || key.startsWith(`${canonical}|`)) this.sessionGrants.delete(key);
    }
    this.persist();
    return removed;
  }

  /**
   * Ask the user (or reuse a remembered/session grant).  A missing prompt sink
   * or a timeout resolves to `deny`; permission is never granted implicitly.
   */
  request(
    origin: unknown,
    permission: unknown,
    options: { mediaTypes?: string[]; devices?: SitePermissionDevice[]; sources?: SitePermissionDevice[] } = {},
  ): Promise<SitePermissionResponse | null> {
    const canonical = normalizeSitePermissionOrigin(origin);
    if (!canonical || !isEmbeddedBrowserPermission(permission)) {
      return Promise.resolve(null);
    }
    const current = this.check(canonical, permission);
    if (current === 'allowed') return Promise.resolve({ choice: 'allow-once' });
    if (!this.onPrompt) return Promise.resolve(null);
    const prompt: SitePermissionPrompt = {
      id: this.nextPromptId++,
      origin: canonical,
      permission,
      mediaTypes: [...(options.mediaTypes ?? [])].slice(0, 8),
      devices: [...(options.devices ?? [])].slice(0, 50),
      ...(options.sources ? { sources: [...options.sources].slice(0, 50) } : {}),
      requestedAt: this.now(),
    };
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        this.pending.delete(prompt.id);
        resolve(null);
      }, this.promptTimeoutMs);
      (timer as unknown as { unref?: () => void }).unref?.();
      const pending: PendingPrompt = { prompt, resolve, timer };
      this.pending.set(prompt.id, pending);
      try {
        this.onPrompt!(prompt);
      } catch {
        if (timer) clearTimeout(timer);
        this.pending.delete(prompt.id);
        resolve(null);
      }
    });
  }

  /** Resolve one prompt id.  Unknown ids return false (already timed out). */
  resolve(promptId: number, response: SitePermissionResponse): boolean {
    const pending = this.pending.get(promptId);
    if (!pending) return false;
    this.pending.delete(promptId);
    if (pending.timer) clearTimeout(pending.timer);
    const origin = pending.prompt.origin;
    const permission = pending.prompt.permission;
    const choice = response?.choice;
    if (choice === 'allow-site') this.set(origin, permission, true);
    else if (choice === 'allow-once') this.sessionGrants.add(this.key(origin, permission));
    else this.sessionGrants.delete(this.key(origin, permission));
    pending.resolve(choice === 'deny' ? { choice: 'deny' } : {
      choice, ...(response.deviceId ? { deviceId: String(response.deviceId).slice(0, 500) } : {}),
    });
    return true;
  }

  /** Pending prompts (used by a reconnecting renderer and tests). */
  pendingPrompts(): SitePermissionPrompt[] {
    return [...this.pending.values()].map((item) => ({ ...item.prompt }));
  }

  private persist(): void {
    const snapshot = this.snapshot();
    if (this.save) {
      try { this.save(snapshot); } catch { /* the in-memory policy stays authoritative */ }
      return;
    }
    if (!this.storage) return;
    try { this.storage.setItem(BROWSER_SITE_PERMISSION_KEY, JSON.stringify(snapshot)); } catch { /* quota */ }
  }
}

let singleton: EmbeddedBrowserPermissionPolicy | null = null;

export function embeddedBrowserPermissionPolicy(): EmbeddedBrowserPermissionPolicy {
  if (!singleton) singleton = new EmbeddedBrowserPermissionPolicy();
  return singleton;
}

export function setEmbeddedBrowserPermissionPolicy(policy: EmbeddedBrowserPermissionPolicy | null): void {
  singleton = policy;
}