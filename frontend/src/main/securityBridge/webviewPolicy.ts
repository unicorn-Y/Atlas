/**
 * `<webview>` containment (audit P0-6).
 *
 * The browser panel is ordinary web content: no preload, no Node, its own session, and
 * only `http:`/`https:` documents. `file:` would turn the panel into a local file reader
 * (secrets under the data root), `javascript:`/`data:` are script injection vectors, and
 * `about:blank`/`blob:` erase the origin. The policy is applied on attach *and* on every
 * later navigation/redirect of the guest, because a page can navigate itself.
 */

import type {
  GuardedGuestContents,
  GuardedWebviewHostContents,
  MutableWebPreferences,
  WritableWebviewParams,
  WebContentsCreatedHost,
} from './contracts.js';
import type { NavigationEvent, WindowOpenDecision } from './policy.js';
import { isAllowedExternalNavigation, isAllowedGuestUrl, isAllowedWebviewAttachSrc } from './policy.js';

export type GuestBlockKind = 'attach' | 'navigate' | 'redirect' | 'window-open';

export const BROWSER_SITE_PERMISSIONS = ['notifications', 'geolocation', 'clipboard-read', 'clipboard-write', 'media'] as const;
export type BrowserSitePermission = typeof BROWSER_SITE_PERMISSIONS[number];

/** Canonical origin key for the persistent, per-site permission table. */
export function browserPermissionOrigin(raw: string): string | null {
  try {
    const url = new URL(raw);
    if ((url.protocol !== 'http:' && url.protocol !== 'https:') || !url.hostname || url.username || url.password) return null;
    return url.origin;
  } catch { return null; }
}

/** Only known permissions and canonical web origins enter the permission table. */
export function normalizeBrowserSitePermissions(value: unknown): Record<string, Partial<Record<BrowserSitePermission, boolean>>> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
  const normalized: Record<string, Partial<Record<BrowserSitePermission, boolean>>> = {};
  for (const [rawOrigin, rawPermissions] of Object.entries(value)) {
    const origin = browserPermissionOrigin(rawOrigin);
    if (!origin || !rawPermissions || typeof rawPermissions !== 'object' || Array.isArray(rawPermissions)) continue;
    const permissions: Partial<Record<BrowserSitePermission, boolean>> = {};
    for (const permission of BROWSER_SITE_PERMISSIONS) {
      const enabled = (rawPermissions as Record<string, unknown>)[permission];
      if (typeof enabled === 'boolean') permissions[permission] = enabled;
    }
    if (Object.keys(permissions).length) normalized[origin] = permissions;
  }
  return normalized;
}

export interface WebviewPolicyOptions {
  /** Session partition forced on every guest (e.g. the browser panel's own partition). */
  readonly partition?: string;
  /** Host hook for `window.open` from a guest; the window itself is always denied. */
  readonly onWindowOpen?: (guest: GuardedGuestContents, url: string) => void;
  /** Fallback for `window.open` when no host hook is provided (HTTPS only). */
  readonly openExternal?: (url: string) => void;
  readonly onBlocked?: (url: string, kind: GuestBlockKind) => void;
}

const DENY_WINDOW_OPEN: WindowOpenDecision = { action: 'deny' };

/** Attribute keys that can re-enable Node, a preload, or an insecure web preference. */
const DANGEROUS_PARAMS = [
  'preload',
  'preloadURL',
  'nodeintegration',
  'nodeIntegration',
  'nodeintegrationinsubframes',
  'nodeIntegrationInSubFrames',
  'plugins',
  'webpreferences',
  'enableblinkfeatures',
  'disableblinkfeatures',
  'disablewebsecurity',
  'allowpopups',
  'webviewtag',
];

/** Renderer-supplied preferences are replaced with the safe baseline, never merged. */
export function sanitizeWebPreferences(preferences: MutableWebPreferences): void {
  delete preferences.preload;
  delete preferences.preloadURL;
  preferences.nodeIntegration = false;
  preferences.nodeIntegrationInWorker = false;
  preferences.nodeIntegrationInSubFrames = false;
  preferences.contextIsolation = true;
  preferences.sandbox = true;
  preferences.webSecurity = true;
  preferences.allowRunningInsecureContent = false;
  preferences.experimentalFeatures = false;
  preferences.webviewTag = false;
  preferences.enableBlinkFeatures = '';
  preferences.additionalArguments = [];
}

/** Strip the `<webview>` attributes that could undo `sanitizeWebPreferences`. */
export function sanitizeWebviewParams(params: WritableWebviewParams, options: WebviewPolicyOptions = {}): void {
  for (const key of DANGEROUS_PARAMS) delete params[key];
  if (options.partition) params.partition = options.partition;
}

function safeGetType(contents: GuardedGuestContents): string | null {
  try {
    const type = contents.getType?.();
    return typeof type === 'string' ? type : null;
  } catch {
    return null;
  }
}

const guardedGuests = new WeakSet<GuardedGuestContents>();

/**
 * Re-apply the guest navigation policy on a webview's webContents.
 * Idempotent: attaching twice to the same guest is a no-op.
 * @returns a disposer (no-op when the guest was already guarded).
 */
export function attachGuestNavigationPolicy(
  guest: GuardedGuestContents,
  options: WebviewPolicyOptions = {},
): () => void {
  if (guardedGuests.has(guest)) return () => undefined;
  guardedGuests.add(guest);

  const block = (url: string, kind: GuestBlockKind): void => {
    // The event is already cancelled; keep an observer bug from escaping into Electron.
    try { options.onBlocked?.(url, kind); } catch { /* observer failure is not a security decision */ }
  };
  const onNavigate = (event: NavigationEvent, url: string): void => {
    if (isAllowedGuestUrl(url)) return;
    event.preventDefault();
    block(url, 'navigate');
  };
  const onRedirect = (event: NavigationEvent, url: string): void => {
    if (isAllowedGuestUrl(url)) return;
    event.preventDefault();
    block(url, 'redirect');
  };

  guest.setWindowOpenHandler?.((details) => {
    try { options.onWindowOpen?.(guest, details.url); } catch { /* host observer must not escape */ }
    if (!options.onWindowOpen && options.openExternal && isAllowedExternalNavigation(details.url)) {
      try { options.openExternal(details.url); } catch { /* opening a browser link must not throw */ }
    }
    block(details.url, 'window-open');
    return DENY_WINDOW_OPEN;
  });
  guest.on('will-navigate', onNavigate);
  guest.on('will-redirect', onRedirect);

  return () => {
    guardedGuests.delete(guest);
    guest.removeListener?.('will-navigate', onNavigate);
    guest.removeListener?.('will-redirect', onRedirect);
  };
}

/**
 * Attach the `<webview>` attach policy to an embedding webContents: preferences and
 * params are rewritten to the safe baseline and an unsafe initial `src` cancels attach.
 */
export function attachWebviewAttachPolicy(
  contents: GuardedWebviewHostContents,
  options: WebviewPolicyOptions = {},
): () => void {
  const onWillAttach = (event: NavigationEvent, preferences: MutableWebPreferences, params: WritableWebviewParams): void => {
    sanitizeWebPreferences(preferences);
    sanitizeWebviewParams(params, options);
    const src = typeof params.src === 'string' ? params.src : '';
    // An empty src attaches a blank guest; it is inert and every real navigation is
    // still screened by `attachGuestNavigationPolicy` below.
    if (src && !isAllowedWebviewAttachSrc(src)) {
      options.onBlocked?.(src, 'attach');
      event.preventDefault();
    }
  };
  const onDidAttach = (_event: NavigationEvent, guest: GuardedGuestContents): void => {
    attachGuestNavigationPolicy(guest, options);
  };
  contents.on('will-attach-webview', onWillAttach);
  contents.on('did-attach-webview', onDidAttach);
  return () => {
    contents.removeListener?.('will-attach-webview', onWillAttach);
    contents.removeListener?.('did-attach-webview', onDidAttach);
  };
}

/**
 * Process-wide installation: sanitize every `<webview>` attach and guard every guest
 * contents as soon as Electron creates it (the guest does not need an embedder hook).
 */
export function installWebviewPolicy(app: WebContentsCreatedHost, options: WebviewPolicyOptions = {}): () => void {
  const onCreated = (_event: NavigationEvent, contents: GuardedWebviewHostContents): void => {
    attachWebviewAttachPolicy(contents, options);
    if (safeGetType(contents) === 'webview') attachGuestNavigationPolicy(contents, options);
  };
  app.on('web-contents-created', onCreated);
  return () => { app.removeListener?.('web-contents-created', onCreated); };
}
