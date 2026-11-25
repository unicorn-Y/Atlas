/**
 * IPC sender verification for the privileged desktop API (audit P0-3).
 *
 * `update:release-*`, `update:*`, `dialog:*` and the rest of the owner-scoped handlers
 * must only run for a message that came from the main frame of the Atlas app shell.
 * `event.senderFrame` is nullable (the frame can be gone); a subframe, a guest webview
 * or any URL outside the app allowlist is refused — there is no "unknown but probably
 * fine" branch.
 */

import type { GuardedSenderEvent } from './contracts.js';

export type SenderRejectionReason =
  | 'missing-event'
  | 'missing-sender'
  | 'missing-sender-frame'
  | 'missing-frame-url'
  | 'destroyed-sender'
  | 'subframe-sender'
  | 'guest-sender'
  | 'untrusted-frame-url'
  | 'untrusted-contents-url';

export interface IpcSenderPolicy {
  /** The app-shell URL predicate (`isTrustedAppUrl` bound to the electron.ts policy). */
  readonly isTrustedPage: (url: string) => boolean;
  /** Refuse senders coming from a `<webview>`/devtools/background contents. Default `true`. */
  readonly rejectGuestSenders?: boolean;
  /**
   * Also require `sender.getURL()` to pass `isTrustedPage`.
   * Default `false` because the main-frame URL is the authoritative check; enable it when
   * the renderer's contents URL is known to be committed at call time.
   */
  readonly requireContentsUrl?: boolean;
}

/** Contents types that never legitimately own the privileged preload API. */
const GUEST_CONTENTS_TYPES = new Set(['webview', 'backgroundPage', 'devtools']);

export function appSenderPolicy(
  isTrustedPage: (url: string) => boolean,
  options: Omit<IpcSenderPolicy, 'isTrustedPage'> = {},
): IpcSenderPolicy {
  return { isTrustedPage, ...options };
}

/**
 * @returns `null` when the IPC event is a trusted app-shell sender, otherwise the
 *          specific reason it must be rejected.
 */
export function senderRejectionReason(
  event: GuardedSenderEvent | null | undefined,
  policy: IpcSenderPolicy,
): SenderRejectionReason | null {
  if (!event || typeof event !== 'object') return 'missing-event';
  const sender = event.sender;
  if (!sender || typeof sender !== 'object') return 'missing-sender';
  const frame = event.senderFrame;
  // A destroyed frame reports `null`; it must never be treated as trusted.
  if (!frame) return 'missing-sender-frame';
  const url = frame.url;
  if (typeof url !== 'string' || !url) return 'missing-frame-url';
  if (sender.isDestroyed?.() === true) return 'destroyed-sender';
  // Only the top frame of the app window may call privileged APIs; a subframe could be
  // an iframe inside the app page.
  if (!sender.mainFrame || frame !== sender.mainFrame) return 'subframe-sender';
  if (policy.rejectGuestSenders !== false) {
    const type = sender.getType?.();
    if (typeof type === 'string' && GUEST_CONTENTS_TYPES.has(type)) return 'guest-sender';
  }
  let trustedFrame = false;
  try { trustedFrame = policy.isTrustedPage(url) === true; } catch { trustedFrame = false; }
  if (!trustedFrame) return 'untrusted-frame-url';
  if (policy.requireContentsUrl) {
    let trustedContents = false;
    try {
      const contentsUrl = sender.getURL?.();
      trustedContents = typeof contentsUrl === 'string' && contentsUrl.length > 0 && policy.isTrustedPage(contentsUrl) === true;
    } catch { trustedContents = false; }
    if (!trustedContents) return 'untrusted-contents-url';
  }
  return null;
}

export function isTrustedSenderEvent(
  event: GuardedSenderEvent | null | undefined,
  policy: IpcSenderPolicy,
): boolean {
  return senderRejectionReason(event, policy) === null;
}

/**
 * Throws unless the IPC event is the main frame of the Atlas app shell.
 * Wrap every privileged `ipcMain.handle`/`ipcMain.on` with this (or the prebound guard).
 */
export function assertTrustedSender(
  event: GuardedSenderEvent | null | undefined,
  policy: IpcSenderPolicy,
  message = '此操作仅允许 Atlas 应用页面调用。',
): void {
  const reason = senderRejectionReason(event, policy);
  // The base sentence stays intact (existing callers assert it verbatim); the reason is appended.
  if (reason) throw new Error(`${message}（${reason}）`);
}

/** Named contract alias used by `electron.ts` for the `update:release-*` handlers. */
export function assertTrustedAppSender(
  event: GuardedSenderEvent | null | undefined,
  policy: IpcSenderPolicy,
): void {
  assertTrustedSender(event, policy);
}

/** Prebind the policy so handlers read `assertSender(event)` (keeps electron.ts terse). */
export function createAppSenderGuard(policy: IpcSenderPolicy): (event: GuardedSenderEvent | null | undefined) => void {
  return (event) => { assertTrustedAppSender(event, policy); };
}