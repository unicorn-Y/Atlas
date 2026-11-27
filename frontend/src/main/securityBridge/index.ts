/**
 * Atlas desktop security bridge — the single authority for renderer trust.
 *
 * `electron.ts` imports from here instead of re-implementing origin/file comparisons:
 * - `policy`          : pure URL + page predicates (dev origin / packaged files)
 * - `ipcSenderPolicy` : `assertTrustedAppSender` for every privileged IPC handler
 * - `navigationGuard` : `will-navigate` / `will-redirect` / window-open containment
 * - `tokenAttachGuard`: backend token only for a currently trusted app page
 * - `webviewPolicy`   : `<webview>` protocol allowlist + attach sanitization
 */

export type {
  AppTrustPolicy,
  NavigationEvent,
  WindowOpenDecision,
} from './policy.js';
export {
  createAppTrustPolicy,
  devServerOrigin,
  isAllowedExternalNavigation,
  isAllowedGuestUrl,
  isAllowedWebviewAttachSrc,
  isSafePageFile,
  isTrustedAppUrl,
  isTrustedAuxiliaryPageUrl,
  isTrustedSenderUrl,
} from './policy.js';

export type {
  GuardedGuestContents,
  GuardedNavigationTarget,
  GuardedSenderContents,
  GuardedSenderEvent,
  GuardedTokenContents,
  GuardedWebContents,
  GuardedWebviewHostContents,
  MutableWebPreferences,
  WritableWebviewParams,
  WebContentsCreatedHost,
} from './contracts.js';

export type { IpcSenderPolicy, SenderRejectionReason } from './ipcSenderPolicy.js';
export {
  appSenderPolicy,
  assertTrustedAppSender,
  assertTrustedSender,
  createAppSenderGuard,
  isTrustedSenderEvent,
  senderRejectionReason,
} from './ipcSenderPolicy.js';

export type {
  NavigationGuardTarget,
  NavigationKind,
  WindowNavigationPolicy,
} from './navigationGuard.js';
export {
  appWindowNavigationPolicy,
  attachWindowNavigationGuard,
  auxiliaryWindowNavigationPolicy,
} from './navigationGuard.js';

export type {
  BackendTokenGuard,
  BackendTokenGuardOptions,
  PageTrustPredicate,
} from './tokenAttachGuard.js';
export {
  createBackendTokenGuard,
  isTrustedTokenRecipient,
} from './tokenAttachGuard.js';

export type { GuestBlockKind, WebviewPolicyOptions } from './webviewPolicy.js';
export {
  attachGuestNavigationPolicy,
  attachWebviewAttachPolicy,
  installWebviewPolicy,
  sanitizeWebPreferences,
  sanitizeWebviewParams,
} from './webviewPolicy.js';

export { isRunnablePath } from './executableOpenGuard.js';
export { applyDesktopNetworkPolicy, buildDesktopProxyConfig } from './desktopNetworkPolicy.js';
