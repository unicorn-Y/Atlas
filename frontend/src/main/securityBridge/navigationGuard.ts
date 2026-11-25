/**
 * Navigation containment for every Atlas BrowserWindow that carries the preload API
 * (main window, conversation windows, side chat, floating composer, pet overlay and
 * the task HUD).
 *
 * A window with a preload and the backend token must never become a view onto a page
 * the app does not ship: any navigation to an untrusted URL is cancelled and, at most,
 * handed to the system browser when it is a plain HTTPS link. Window creation from the
 * renderer is always denied — a new window would bypass these guards until re-attached.
 */

import type {
  GuardedNavigationTarget,
  GuardedWebContents,
} from './contracts.js';
import type { NavigationEvent, WindowOpenDecision } from './policy.js';
import { isAllowedExternalNavigation } from './policy.js';

export type NavigationKind = 'navigate' | 'redirect' | 'window-open';

export interface WindowNavigationPolicy {
  /** True only for pages this window is allowed to display (the app shell / its own page). */
  readonly isTrustedUrl: (url: string) => boolean;
  /** Opens an allowed external link (normally `shell.openExternal`). */
  readonly openExternal?: (url: string) => void;
  /** Observer for a blocked navigation; used to route `atlas://` deep links or log diagnostics. */
  readonly onBlockedNavigation?: (url: string, kind: NavigationKind) => void;
  /** Block server-side redirects as well (default `true`). */
  readonly guardRedirects?: boolean;
}

export type NavigationGuardTarget = GuardedNavigationTarget | GuardedWebContents;

function contentsOf(target: NavigationGuardTarget): GuardedWebContents {
  return 'webContents' in target ? target.webContents : target;
}

const DENY_WINDOW_OPEN: WindowOpenDecision = { action: 'deny' };

/**
 * Attach the navigation policy to a window (or its webContents).
 * @returns a disposer that removes the listeners (the window-open handler stays denied).
 */
export function attachWindowNavigationGuard(
  target: NavigationGuardTarget,
  policy: WindowNavigationPolicy,
): () => void {
  const contents = contentsOf(target);

  const block = (url: string, kind: NavigationKind): void => {
    // The navigation is already cancelled at this point; a bug in an observer must not
    // escape into Electron's event emitter, so both callbacks are contained.
    try { policy.onBlockedNavigation?.(url, kind); } catch { /* observer failure is not a security decision */ }
    if (policy.openExternal && isAllowedExternalNavigation(url)) {
      try { policy.openExternal(url); } catch { /* opening a browser link must not throw into the guard */ }
    }
  };

  const onNavigate = (event: NavigationEvent, url: string): void => {
    if (policy.isTrustedUrl(url)) return;
    event.preventDefault();
    block(url, 'navigate');
  };
  const onRedirect = (event: NavigationEvent, url: string): void => {
    if (policy.isTrustedUrl(url)) return;
    event.preventDefault();
    block(url, 'redirect');
  };

  // Never let the renderer spawn a window of its own; allowed links go to the OS browser.
  contents.setWindowOpenHandler?.((details) => {
    block(details.url, 'window-open');
    return DENY_WINDOW_OPEN;
  });
  contents.on('will-navigate', onNavigate);
  if (policy.guardRedirects !== false) contents.on('will-redirect', onRedirect);

  return () => {
    contents.removeListener?.('will-navigate', onNavigate);
    contents.removeListener?.('will-redirect', onRedirect);
  };
}

/**
 * Navigation policy for a full app page (main window, conversation window, side chat):
 * the Atlas bundle is trusted, everything else is blocked and HTTPS links are external.
 */
export function appWindowNavigationPolicy(
  isTrustedUrl: (url: string) => boolean,
  hooks: {
    readonly openExternal?: (url: string) => void;
    readonly onBlockedNavigation?: (url: string, kind: NavigationKind) => void;
  } = {},
): WindowNavigationPolicy {
  return { isTrustedUrl, ...hooks };
}

/**
 * Navigation policy for an auxiliary window: it may only display its own bundled page,
 * and it never opens external links (those surfaces are not browsers).
 */
export function auxiliaryWindowNavigationPolicy(
  isTrustedUrl: (url: string) => boolean,
  hooks: { readonly onBlockedNavigation?: (url: string, kind: NavigationKind) => void } = {},
): WindowNavigationPolicy {
  return { isTrustedUrl, guardRedirects: true, ...hooks };
}