/**
 * Single authority for the Atlas desktop renderer-trust rules (audit P0-3 / P0-6).
 *
 * Every security bridge module — navigation, IPC sender, backend token and
 * `<webview>` — and `electron.ts` itself must decide URL trust here instead of
 * re-implementing origin comparisons inline. Every predicate is fail-closed:
 * anything that cannot be parsed, resolved, or matched against an explicit
 * allowlist is rejected, never "allowed by default".
 */

import path from 'node:path';
import { fileURLToPath } from 'node:url';

/** Minimal shape of an Electron cancellable event (used for structural typing). */
export interface NavigationEvent {
  preventDefault(): void;
}

/** Minimal shape of Electron's `setWindowOpenHandler` result. */
export type WindowOpenDecision = { readonly action: 'deny' } | { readonly action: 'allow' };

/** Renderer trust inputs: the dev-server URL when developing, packaged pages otherwise. */
export interface AppTrustPolicy {
  /** Exact dev-server origin, or `null` in a packaged build. */
  readonly devOrigin: string | null;
  /** Absolute directory that holds the built renderer pages (`frontend/dist`). */
  readonly rendererRoot: string;
}

const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '[::1]']);
const PAGE_FILE_PATTERN = /^[a-z0-9][a-z0-9._-]*\.html$/i;

/**
 * Parse the dev-server URL into an origin the renderer may be trusted on.
 *
 * Only loopback HTTP(S) dev servers qualify. A remote origin (whether from a bad
 * build config or a tampered environment) would hand the preload API, IPC and the
 * backend token to that origin, so it yields `null` — i.e. nothing is trusted.
 */
export function devServerOrigin(raw: string | null | undefined): string | null {
  if (typeof raw !== 'string' || !raw.trim()) return null;
  let parsed: URL;
  try { parsed = new URL(raw.trim()); } catch { return null; }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
  if (parsed.username || parsed.password) return null;
  const hostname = parsed.hostname.toLowerCase();
  const loopback = LOOPBACK_HOSTS.has(hostname) || /^127(?:\.\d{1,3}){3}$/.test(hostname);
  return loopback ? parsed.origin : null;
}

export function createAppTrustPolicy(options: {
  readonly devServerUrl?: string | null;
  readonly rendererRoot: string;
}): AppTrustPolicy {
  return {
    devOrigin: devServerOrigin(options.devServerUrl),
    rendererRoot: path.resolve(options.rendererRoot),
  };
}

/** True when this page-file name can be resolved under the renderer root. */
export function isSafePageFile(pageFile: string): boolean {
  return typeof pageFile === 'string'
    && PAGE_FILE_PATTERN.test(pageFile)
    && path.basename(pageFile) === pageFile
    && !pageFile.includes('..');
}

function packagedPagePath(policy: AppTrustPolicy, pageFile: string): string | null {
  if (!isSafePageFile(pageFile)) return null;
  return path.resolve(policy.rendererRoot, pageFile);
}

function normalizePath(value: string): string {
  const resolved = path.resolve(value);
  return process.platform === 'win32' ? resolved.toLowerCase() : resolved;
}

/**
 * Compare a `file:` URL with the expected on-disk page.
 *
 * `fileURLToPath` (not string slicing) decodes the URL and rejects encoded path
 * separators, so `index.html%2f..%2f..%2fevil.html` cannot alias the trusted page.
 * Query and hash are ignored because conversation windows use them as routing.
 */
function isSameFilePage(raw: string, expectedPath: string): boolean {
  let parsed: URL;
  try { parsed = new URL(raw); } catch { return false; }
  if (parsed.protocol !== 'file:') return false;
  if (parsed.username || parsed.password || parsed.port || parsed.host) return false;
  let actualPath: string;
  try { actualPath = fileURLToPath(parsed); } catch { return false; }
  return normalizePath(actualPath) === normalizePath(expectedPath);
}

function isSameDevOrigin(raw: string, origin: string): boolean {
  let parsed: URL;
  try { parsed = new URL(raw); } catch { return false; }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
  if (parsed.username || parsed.password) return false;
  return parsed.origin === origin;
}

/**
 * Is this URL the Atlas app shell (`index.html`)?
 *
 * Dev and packaged modes are mutually exclusive: when a dev server is configured,
 * only that origin counts; otherwise only the packaged entry file counts. `about:`,
 * `data:`, `javascript:`, `blob:` and `chrome-extension:` therefore never qualify.
 */
export function isTrustedAppUrl(raw: string, policy: AppTrustPolicy): boolean {
  if (typeof raw !== 'string' || !raw) return false;
  if (policy.devOrigin) return isSameDevOrigin(raw, policy.devOrigin);
  const appPage = packagedPagePath(policy, 'index.html');
  return appPage !== null && isSameFilePage(raw, appPage);
}

/** Is this URL one of the auxiliary windows' own bundled pages? */
export function isTrustedAuxiliaryPageUrl(raw: string, pageFile: string, policy: AppTrustPolicy): boolean {
  if (typeof raw !== 'string' || !raw || !isSafePageFile(pageFile)) return false;
  if (policy.devOrigin) {
    let parsed: URL;
    try { parsed = new URL(raw); } catch { return false; }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
    if (parsed.username || parsed.password) return false;
    return parsed.origin === policy.devOrigin && parsed.pathname === `/${pageFile}`;
  }
  const page = packagedPagePath(policy, pageFile);
  return page !== null && isSameFilePage(raw, page);
}

/**
 * IPC senders must be the app shell itself. Auxiliary surfaces (floating composer,
 * pet overlay, task HUD, side chat is still index.html and therefore allowed) are
 * handled by their own owner-scoped checks, not by the general app-API gate.
 */
export function isTrustedSenderUrl(raw: string, policy: AppTrustPolicy): boolean {
  return isTrustedAppUrl(raw, policy);
}

/**
 * Guest (`<webview>`) pages may only be real web documents. `file:` would turn the
 * browser panel into a local file reader, `javascript:`/`data:` are script vectors,
 * and `blob:`/`about:blank` bypass the origin model entirely.
 */
export function isAllowedGuestUrl(raw: string, options: { readonly allowAboutBlank?: boolean } = {}): boolean {
  if (typeof raw !== 'string' || !raw) return false;
  let parsed: URL;
  try { parsed = new URL(raw); } catch { return false; }
  if (options.allowAboutBlank === true && parsed.protocol === 'about:' && parsed.pathname === 'blank' && !parsed.username && !parsed.password) {
    return true;
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
  if (parsed.username || parsed.password) return false;
  return parsed.hostname.length > 0;
}

/** Initial `<webview src>` may additionally be blank; navigation may not. */
export function isAllowedWebviewAttachSrc(raw: string): boolean {
  return isAllowedGuestUrl(raw, { allowAboutBlank: true });
}

/**
 * Links handed to the operating system's browser: HTTPS only, no credentials.
 * `http:` links, `file:` links and custom schemes are all refused because a
 * compromised renderer could otherwise hand the OS an executable/UNC target.
 */
export function isAllowedExternalNavigation(raw: string): boolean {
  if (typeof raw !== 'string' || !raw) return false;
  let parsed: URL;
  try { parsed = new URL(raw); } catch { return false; }
  if (parsed.protocol !== 'https:') return false;
  if (parsed.username || parsed.password) return false;
  return parsed.hostname.length > 0;
}