/**
 * Structural contracts shared by the security bridge.
 *
 * Deliberately structural rather than `import type { BrowserWindow } from 'electron'`:
 * the guards can then be unit-tested with plain objects, while Electron's real
 * `BrowserWindow` / `WebContents` / `IpcMainInvokeEvent` remain assignable to them
 * (see `contracts.test.ts`, which type-checks that compatibility).
 */

import type { NavigationEvent, WindowOpenDecision } from './policy.js';

/** Subset of `Electron.WebContents` used by the window navigation guard. */
export interface GuardedWebContents {
  getURL?(): string;
  getType?(): string;
  isDestroyed?(): boolean;
  setWindowOpenHandler?(handler: (details: { readonly url: string }) => WindowOpenDecision): void;
  on(event: 'will-navigate', listener: (event: NavigationEvent, url: string) => void): unknown;
  on(event: 'will-redirect', listener: (event: NavigationEvent, url: string) => void): unknown;
  removeListener?(event: 'will-navigate' | 'will-redirect', listener: (event: NavigationEvent, url: string) => void): unknown;
}

/** A `BrowserWindow`-like object: the guards accept either this or a webContents. */
export interface GuardedNavigationTarget {
  readonly webContents: GuardedWebContents;
  isDestroyed?(): boolean;
}

/** Subset of `Electron.WebContents` used by `assertTrustedAppSender`. */
export interface GuardedSenderContents {
  readonly mainFrame?: unknown;
  getURL?(): string;
  getType?(): string;
  isDestroyed?(): boolean;
}

/** Subset of `IpcMainEvent` / `IpcMainInvokeEvent` (senderFrame may be `null`). */
export interface GuardedSenderEvent {
  readonly sender: GuardedSenderContents;
  readonly senderFrame: { readonly url?: string } | null;
}

/** Subset of `Electron.WebContents` used by the backend-token guard. */
export interface GuardedTokenContents {
  readonly id?: number;
  getURL(): string;
  getType?(): string;
  isDestroyed?(): boolean;
  on(event: 'will-navigate', listener: (event: NavigationEvent, url: string) => void): unknown;
  on(event: 'did-navigate', listener: (event: NavigationEvent, url: string) => void): unknown;
  on(event: 'did-finish-load', listener: () => void): unknown;
  on(event: 'destroyed', listener: () => void): unknown;
  removeListener?(event: string, listener: (...args: never[]) => void): unknown;
}

/** The mutable subset of `Electron.WebPreferences` a `<webview>` may ask for. */
export interface MutableWebPreferences {
  preload?: string;
  preloadURL?: string;
  nodeIntegration?: boolean;
  nodeIntegrationInWorker?: boolean;
  nodeIntegrationInSubFrames?: boolean;
  contextIsolation?: boolean;
  sandbox?: boolean;
  webSecurity?: boolean;
  allowRunningInsecureContent?: boolean;
  experimentalFeatures?: boolean;
  webviewTag?: boolean;
  enableBlinkFeatures?: string;
  additionalArguments?: string[];
}

/** `will-attach-webview` params: the raw `<webview>` attribute strings. */
export type WritableWebviewParams = Record<string, string>;

/** Subset of `Electron.WebContents` for a guest (`<webview>`) renderer. */
export interface GuardedGuestContents {
  getURL?(): string;
  getType?(): string;
  isDestroyed?(): boolean;
  loadURL?(url: string): unknown;
  setWindowOpenHandler?(handler: (details: { readonly url: string }) => WindowOpenDecision): void;
  on(event: 'will-navigate', listener: (event: NavigationEvent, url: string) => void): unknown;
  on(event: 'will-redirect', listener: (event: NavigationEvent, url: string) => void): unknown;
  removeListener?(event: string, listener: (...args: never[]) => void): unknown;
}

/**
 * Subset of `Electron.WebContents` that can embed a `<webview>`.
 *
 * The guest members are repeated instead of `extends GuardedGuestContents`: a derived
 * interface that redeclares an overloaded method *replaces* the inherited signatures,
 * so the navigation overloads must be listed next to the attach ones.
 */
export interface GuardedWebviewHostContents {
  getURL?(): string;
  getType?(): string;
  isDestroyed?(): boolean;
  loadURL?(url: string): unknown;
  setWindowOpenHandler?(handler: (details: { readonly url: string }) => WindowOpenDecision): void;
  on(event: 'will-navigate', listener: (event: NavigationEvent, url: string) => void): unknown;
  on(event: 'will-redirect', listener: (event: NavigationEvent, url: string) => void): unknown;
  on(
    event: 'will-attach-webview',
    listener: (event: NavigationEvent, preferences: MutableWebPreferences, params: WritableWebviewParams) => void,
  ): unknown;
  on(event: 'did-attach-webview', listener: (event: NavigationEvent, guest: GuardedGuestContents) => void): unknown;
  removeListener?(event: string, listener: (...args: never[]) => void): unknown;
}

/** Subset of `Electron.App` that emits `web-contents-created`. */
export interface WebContentsCreatedHost {
  on(
    event: 'web-contents-created',
    listener: (event: NavigationEvent, contents: GuardedWebviewHostContents) => void,
  ): unknown;
  removeListener?(event: string, listener: (...args: never[]) => void): unknown;
}