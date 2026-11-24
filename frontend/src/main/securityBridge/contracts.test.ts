/**
 * Compile-time compatibility proof: Electron's real main-process types must satisfy the
 * structural contracts the security bridge consumes, so `electron.ts` can pass its
 * BrowserWindow / WebContents / IpcMainInvokeEvent values without casts.
 */
import { describe, expect, it } from 'vitest';
import type { App, BrowserWindow, IpcMainEvent, IpcMainInvokeEvent, WebContents } from 'electron';
import type {
  GuardedGuestContents,
  GuardedNavigationTarget,
  GuardedSenderEvent,
  GuardedTokenContents,
  GuardedWebContents,
  GuardedWebviewHostContents,
  WebContentsCreatedHost,
} from './index.js';
import * as bridge from './index.js';

// Each assignment is erased at runtime; TypeScript enforces assignability here.
const asNavigationTarget = (win: BrowserWindow): GuardedNavigationTarget => win;
const asWebContents = (contents: WebContents): GuardedWebContents => contents;
const asInvokeSender = (event: IpcMainInvokeEvent): GuardedSenderEvent => event;
const asEventSender = (event: IpcMainEvent): GuardedSenderEvent => event;
const asTokenContents = (contents: WebContents): GuardedTokenContents => contents;
const asGuestContents = (contents: WebContents): GuardedGuestContents => contents;
const asWebviewHost = (contents: WebContents): GuardedWebviewHostContents => contents;
const asCreatedHost = (app: App): WebContentsCreatedHost => app;

describe('security bridge contracts', () => {
  it('stays assignable from the real Electron main-process types', () => {
    expect([asNavigationTarget, asWebContents, asInvokeSender, asEventSender, asTokenContents, asGuestContents, asWebviewHost, asCreatedHost])
      .toHaveLength(8);
  });

  it('exports the single-authority API used by electron.ts', () => {
    expect(bridge.isTrustedAppUrl).toBeTypeOf('function');
    expect(bridge.isTrustedAuxiliaryPageUrl).toBeTypeOf('function');
    expect(bridge.isTrustedSenderUrl).toBeTypeOf('function');
    expect(bridge.assertTrustedAppSender).toBeTypeOf('function');
    expect(bridge.createAppSenderGuard).toBeTypeOf('function');
    expect(bridge.attachWindowNavigationGuard).toBeTypeOf('function');
    expect(bridge.createBackendTokenGuard).toBeTypeOf('function');
    expect(bridge.isTrustedTokenRecipient).toBeTypeOf('function');
    expect(bridge.installWebviewPolicy).toBeTypeOf('function');
    expect(bridge.sanitizeWebPreferences).toBeTypeOf('function');
    expect(bridge.sanitizeWebviewParams).toBeTypeOf('function');
  });
});