/**
 * Backend credential containment for `attachBackendToken`.
 *
 * The backend token unlocks the whole Atlas HTTP/WS API, so it may only be attached to
 * requests made by a webContents that is *currently* displaying a trusted Atlas page.
 * Checking the URL only when the window is created is not enough: a renderer that
 * navigates elsewhere (or a guest created later) must lose the credential, and the
 * decision has to fail closed while a navigation is in flight.
 */

import type { GuardedTokenContents } from './contracts.js';
import type { NavigationEvent } from './policy.js';

export type PageTrustPredicate = (url: string) => boolean;

export interface BackendTokenGuardOptions {
  /** Guest (`webview`) contents never get a backend credential by default. */
  readonly allowGuests?: boolean;
}

export interface BackendTokenGuard {
  /** Start tracking a window's webContents with its own page predicate. Returns a detach function. */
  watch(contents: GuardedTokenContents, isTrustedPage: PageTrustPredicate): () => void;
  /** Request-time decision. Fail-closed for unknown, revoked, destroyed or guest contents. */
  allows(contents: GuardedTokenContents): boolean;
  /** True when a navigation has revoked (and not yet restored) the credential. */
  isRevoked(contents: GuardedTokenContents): boolean;
  /** Remove every tracked listener. */
  dispose(): void;
}

interface WatchedEntry {
  isTrustedPage: PageTrustPredicate;
  revoked: boolean;
  detach: () => void;
}

function safeUrl(contents: GuardedTokenContents): string | null {
  try {
    const url = contents.getURL();
    return typeof url === 'string' && url.length > 0 ? url : null;
  } catch {
    return null;
  }
}

function safeType(contents: GuardedTokenContents): string | null {
  try {
    const type = contents.getType?.();
    return typeof type === 'string' ? type : null;
  } catch {
    return null;
  }
}

function safeIsDestroyed(contents: GuardedTokenContents): boolean {
  try { return contents.isDestroyed?.() === true; } catch { return true; }
}

/**
 * Stateless check used by callers that only need the current URL verdict
 * (still fail-closed while the URL is unknown).
 */
export function isTrustedTokenRecipient(
  contents: GuardedTokenContents,
  isTrustedPage: PageTrustPredicate,
  options: BackendTokenGuardOptions = {},
): boolean {
  if (safeIsDestroyed(contents)) return false;
  if (options.allowGuests !== true && safeType(contents) === 'webview') return false;
  const url = safeUrl(contents);
  if (!url) return false;
  try { return isTrustedPage(url) === true; } catch { return false; }
}

export function createBackendTokenGuard(options: BackendTokenGuardOptions = {}): BackendTokenGuard {
  const entries = new WeakMap<GuardedTokenContents, WatchedEntry>();
  const tracked = new Set<GuardedTokenContents>();

  return {
    watch(contents: GuardedTokenContents, isTrustedPage: PageTrustPredicate): () => void {
      entries.get(contents)?.detach();
      tracked.add(contents);
      const recompute = (url: string | null): void => {
        const entry = entries.get(contents);
        if (!entry) return;
        // Unknown/blank URL stays revoked: never attach a credential before the app page commits.
        if (!url) { entry.revoked = true; return; }
        try { entry.revoked = !isTrustedPage(url); } catch { entry.revoked = true; }
      };
      const onWillNavigate = (): void => {
        const entry = entries.get(contents);
        if (entry) entry.revoked = true;
      };
      const onDidNavigate = (_event: NavigationEvent, url: string): void => {
        recompute(typeof url === 'string' && url ? url : safeUrl(contents));
      };
      const onDidFinishLoad = (): void => { recompute(safeUrl(contents)); };
      const onDestroyed = (): void => {
        entries.get(contents)?.detach();
        entries.delete(contents);
        tracked.delete(contents);
      };
      const detach = (): void => {
        contents.removeListener?.('will-navigate', onWillNavigate);
        contents.removeListener?.('did-navigate', onDidNavigate);
        contents.removeListener?.('did-finish-load', onDidFinishLoad);
        contents.removeListener?.('destroyed', onDestroyed);
        tracked.delete(contents);
      };
      entries.set(contents, { isTrustedPage, revoked: true, detach });
      contents.on('will-navigate', onWillNavigate);
      contents.on('did-navigate', onDidNavigate);
      contents.on('did-finish-load', onDidFinishLoad);
      contents.on('destroyed', onDestroyed);
      // A window that is already on a trusted page when the guard is attached keeps working.
      recompute(safeUrl(contents));
      return detach;
    },
    allows(contents: GuardedTokenContents): boolean {
      const entry = entries.get(contents);
      if (!entry || entry.revoked) return false;
      if (safeIsDestroyed(contents)) return false;
      if (options.allowGuests !== true && safeType(contents) === 'webview') return false;
      const url = safeUrl(contents);
      if (!url) return false;
      try { return entry.isTrustedPage(url) === true; } catch { return false; }
    },
    isRevoked(contents: GuardedTokenContents): boolean {
      const entry = entries.get(contents);
      return !entry || entry.revoked;
    },
    dispose(): void {
      for (const contents of tracked) {
        const entry = entries.get(contents);
        if (!entry) continue;
        entry.detach();
        // Disposed tracking must fail closed, not keep a stale approval.
        entry.revoked = true;
      }
      tracked.clear();
    },
  };
}